#!/usr/bin/env python3
"""Mirror curated Chocolatey packages (wrapper .nupkg only) from community.chocolatey.org.

Reads packages.yaml, resolves the dependency closure declared in each .nuspec, downloads every
.nupkg into downloads/, and writes catalog.json with provenance (source URL, hash, size,
dependencies, vendor download URLs + checksums extracted from tools/chocolateyInstall.ps1).
Embedded installers are replaced by a download from the vendor (link_only), except choco itself.
"""
import base64
import hashlib
import io
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOWNLOADS = ROOT / "downloads"
CATALOG = ROOT / "catalog.json"

NS = {
    "a": "http://www.w3.org/2005/Atom",
    "d": "http://schemas.microsoft.com/ado/2007/08/dataservices",
    "m": "http://schemas.microsoft.com/ado/2007/08/dataservices/metadata",
}
UA = "openframe-chocolatey-packages-sync/0.1 (+https://flamingo.cx)"
BINARY_EXT = (".exe", ".msi", ".msu", ".msp", ".zip", ".7z", ".cab")
KEEP_EMBEDDED = {"chocolatey"}  # choco.exe has no vendor URL, and endpoints bootstrap choco from this feed


def read_packages_yaml(path: Path):
    """Minimal reader for the flat packages.yaml layout (no PyYAML dependency on the runner)."""
    source, pkgs, cur = None, [], None
    for raw in path.read_text().splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if line.startswith("source:"):
            source = line.split(":", 1)[1].strip()
        elif line.strip().startswith("- id:"):
            cur = {"id": line.split(":", 1)[1].strip(), "version": "latest"}
            pkgs.append(cur)
        elif cur and line.strip().startswith("version:"):
            cur["version"] = line.split(":", 1)[1].strip()
        elif cur and line.strip().startswith("also:"):
            cur["also"] = line.split(":", 1)[1].strip()
    return source, pkgs


def get(url: str, accept="application/atom+xml", retries=4) -> bytes:
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503) or attempt == retries - 1:  # community feed rate-limits aggressively
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == retries - 1:
                raise
        time.sleep(5 * (attempt + 1))


def prop(entry, name):
    el = entry.find(f"m:properties/d:{name}", NS)
    return (el.text or "").strip() if el is not None else ""


def find_versions(source: str, pkg_id: str, exempted: str = ""):
    """All approved, non-prerelease versions of a package id, plus the exempted one asked for, newest published first."""
    url = f"{source}FindPackagesById()?id='{pkg_id}'&$orderby=Published%20desc"
    entries = []
    while url:
        root = ET.fromstring(get(url))
        for e in root.findall("a:entry", NS):
            approved = prop(e, "IsApproved") == "true"
            if prop(e, "Version") == exempted and prop(e, "PackageStatus") == "Exempted":
                approved = True
            if approved and prop(e, "IsPrerelease") != "true":
                entries.append({
                    "version": prop(e, "Version"),
                    "published": prop(e, "Published"),
                    "package_hash": prop(e, "PackageHash"),
                    "package_hash_algorithm": prop(e, "PackageHashAlgorithm"),
                    "package_size": int(prop(e, "PackageSize") or 0),
                    "license_url": prop(e, "LicenseUrl"),
                    "project_url": prop(e, "ProjectUrl"),
                    "dependencies": prop(e, "Dependencies"),
                    "download_url": e.find("a:content", NS).attrib.get("src", ""),
                })
        nxt = root.find("a:link[@rel='next']", NS)
        url = nxt.attrib["href"] if nxt is not None else None
    return entries


def version_key(v: str):
    """Numeric NuGet version order; prereleases are already filtered out."""
    return tuple(int(x) if x.isdigit() else 0 for x in v.split("-")[0].split("."))


def pick(entries, wanted: str):
    # highest version, not newest published: a fix to an older line can be published after a newer release
    if wanted == "latest":
        return max(entries, key=lambda e: version_key(e["version"]))
    for e in entries:
        if e["version"] == wanted:
            return e
    raise SystemExit(f"version {wanted} not found")


def parse_dependencies(spec: str):
    """Chocolatey OData format: 'id:range:framework|id:range:'. '[1.2.3]' pins, '1.2.3' is a minimum."""
    deps = []
    for part in filter(None, spec.split("|")):
        bits = part.split(":")
        dep_id, rng = bits[0], (bits[1] if len(bits) > 1 else "")
        deps.append({"id": dep_id, "range": rng})
    return deps


def range_to_version(rng: str):
    m = re.fullmatch(r"\[([^,\]]+)\]", rng or "")
    return m.group(1) if m else "latest"


def nuspec_meta(nupkg: bytes):
    """Read id/version/license/dependencies from the .nuspec inside the package."""
    with zipfile.ZipFile(io.BytesIO(nupkg)) as z:
        names = z.namelist()
        spec_name = next(n for n in names if n.endswith(".nuspec") and "/" not in n)
        root = ET.fromstring(z.read(spec_name))
        ns = {"n": root.tag.split("}")[0].strip("{")}
        md = root.find("n:metadata", ns)
        text = lambda tag: (md.findtext(f"n:{tag}", default="", namespaces=ns) or "").strip()
        deps = [
            {"id": d.attrib["id"], "range": d.attrib.get("version", "")}
            for d in root.iterfind(".//n:dependency", ns)
        ]
        install = next((n for n in names if n.lower() == "tools/chocolateyinstall.ps1"), None)
        script = z.read(install).decode("utf-8", "replace") if install else ""
        return {
            "id": text("id"), "version": text("version"), "title": text("title"),
            "license_url": text("licenseUrl"), "project_url": text("projectUrl"),
            "authors": text("authors"), "dependencies": deps, "files": names,
        }, script


def link_only(pkg_id: str, nupkg: bytes) -> bytes:
    """Replace installers embedded in tools/ with a download from the vendor URL in legal/VERIFICATION.txt.

    Each URL is downloaded here and paired with an embedded file by sha256, so the endpoint gets the same bytes,
    re-checked by choco against that sha256. Every embedded installer must match, or the sync fails.
    """
    with zipfile.ZipFile(io.BytesIO(nupkg)) as z:
        names = z.namelist()
        binaries = [n for n in names if n.lower().startswith("tools/") and n.lower().endswith(BINARY_EXT)]
        if not binaries or pkg_id.lower() in KEEP_EMBEDDED:
            return nupkg
        verification = next((n for n in names if n.lower().endswith("verification.txt")), None)
        text = z.read(verification).decode("utf-8", "replace") if verification else ""
        by_sha = {}
        for url in sorted(set(re.findall(r"https?://[^\s<>'\"]+", text))):
            if urllib.parse.urlparse(url).path.lower().endswith(BINARY_EXT):
                by_sha[hashlib.sha256(get(url, accept="application/octet-stream")).hexdigest()] = url
        files = []
        for n in binaries:
            sha = hashlib.sha256(z.read(n)).hexdigest()
            if sha not in by_sha:
                raise SystemExit(f"{pkg_id}: embedded {n} matches no vendor URL in VERIFICATION.txt")
            files.append((n.split("/", 1)[1].replace("/", "\\"), by_sha[sha], sha))
        install = next(n for n in names if n.lower() == "tools/chocolateyinstall.ps1")
        stub = "\n".join(
            ["# openframe feed: installers download from the vendor instead of shipping in the package",
             "$ofToolsDir = Split-Path -Parent $MyInvocation.MyCommand.Definition"]
            + [f"Get-ChocolateyWebFile -PackageName $env:ChocolateyPackageName -FileFullPath (Join-Path $ofToolsDir '{f}') "
               f"-Url '{u}' -Checksum '{c}' -ChecksumType sha256" for f, u, c in files]) + "\n\n"
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as o:
            for info in z.infolist():
                if info.filename in binaries:
                    continue
                body = z.read(info)
                if info.filename == install:
                    body = ("\ufeff" + stub + body.decode("utf-8-sig")).encode("utf-8")
                o.writestr(info, body)
    print(f"  link-only: {len(files)} installer(s) from the vendor", file=sys.stderr)
    return out.getvalue()


def vendor_links(script: str):
    """Pull the vendor download URLs and checksums out of chocolateyInstall.ps1 (best effort)."""
    urls = sorted(set(re.findall(r"https?://[^\s'\"<>)]+", script)))
    checksums = {}
    for key in ("checksum", "checksum64", "checksumType", "checksumType64"):
        m = re.search(rf"(?i)\b{key}\s*=\s*['\"]([^'\"]+)['\"]", script)
        if m:
            checksums[key] = m.group(1)
    embedded = bool(re.search(r"(?i)Install-ChocolateyInstallPackage|\$toolsDir.*\.(exe|msi|zip)", script))
    return urls, checksums, embedded


def download(pkg_id: str, entry) -> bytes:
    data = get(entry["download_url"], accept="application/octet-stream")
    algo = entry["package_hash_algorithm"].lower()
    if base64.b64encode(hashlib.new(algo, data).digest()).decode() != entry["package_hash"]:
        raise SystemExit(f"{pkg_id} {entry['version']}: {algo} differs from the community PackageHash")
    return link_only(pkg_id, data)


def main():
    source, wanted = read_packages_yaml(ROOT / "packages.yaml")
    DOWNLOADS.mkdir(exist_ok=True)
    queue = [(p["id"], p["version"], "curated") for p in wanted]
    done, catalog = {}, []
    while queue:
        pkg_id, version, reason = queue.pop(0)
        key = pkg_id.lower()
        if key in done:
            continue
        print(f"[{reason}] {pkg_id} {version}", file=sys.stderr)
        entry = pick(find_versions(source, pkg_id), version)
        data = download(pkg_id, entry)
        meta, script = nuspec_meta(data)
        fname = f"{meta['id']}.{meta['version']}.nupkg"
        (DOWNLOADS / fname).write_bytes(data)
        sha256 = hashlib.sha256(data).hexdigest()
        urls, checksums, embedded = vendor_links(script)
        record = {
            "id": meta["id"], "version": meta["version"], "reason": reason,
            "file": fname, "size_bytes": len(data), "sha256": sha256,
            "community": {
                "download_url": entry["download_url"],
                "package_hash_algorithm": entry["package_hash_algorithm"],
                "package_hash": entry["package_hash"],
                "published": entry["published"],
            },
            "license_url": meta["license_url"], "project_url": meta["project_url"],
            "authors": meta["authors"],
            "dependencies": meta["dependencies"],
            "has_install_script": bool(script),
            "vendor_urls": urls, "vendor_checksums": checksums,
            "embeds_binary": embedded,
        }
        catalog.append(record)
        done[key] = record
        for d in meta["dependencies"]:
            queue.append((d["id"], range_to_version(d["range"]), f"dependency of {meta['id']}"))
        time.sleep(1)  # be polite to the community feed
    for p in wanted:
        if "also" in p:
            entry = pick(find_versions(source, p["id"], p["also"]), p["also"])
            print(f"[also, not in the catalog] {p['id']} {entry['version']}", file=sys.stderr)
            (DOWNLOADS / f"{p['id']}.{entry['version']}.nupkg").write_bytes(download(p["id"], entry))
    catalog.sort(key=lambda r: r["id"].lower())
    CATALOG.write_text(json.dumps({"source": source, "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "packages": catalog}, indent=2))
    print(f"{len(catalog)} packages → {DOWNLOADS}, catalog → {CATALOG}", file=sys.stderr)


if __name__ == "__main__":
    main()
