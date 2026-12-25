#!/usr/bin/env python3
"""Submit the prod version of a package to microsoft/winget-pkgs. Prints the change; opens the PR only with --submit.
Usage: winget/submit.py <openframe-client|openframe-console> [--submit]. The manifests are <package>/*.yaml with
$key$ tokens, filled from the prod entry of packages/<package>/envs.json, plus $release_date$ from the release.
"""
import base64
import difflib
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PACKAGES = HERE.parent / "packages"
UPSTREAM = os.environ.get("WINGET_REPO", "microsoft/winget-pkgs")  # a rehearsal points it at the fork
TOKEN = os.environ.get("WINGET_TOKEN", "")


def api(method, path, body=None, missing_ok=False):
    req = urllib.request.Request(f"https://api.github.com/{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Accept": "application/vnd.github+json"})
    if TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if missing_ok and e.code == 404:
            return None
        raise SystemExit(f"{method} {path}: {e.code} {e.read().decode()[:500]}")
    result = json.loads(data) if data else {}
    if isinstance(result, dict) and result.get("errors"):
        raise SystemExit(f"{path}: {result['errors']}")
    return result


def render(folder, prod):
    files = {f.name: f.read_bytes() for f in sorted(folder.glob("*.yaml"))}
    tokens = dict(prod)
    if any(b"$release_date$" in d for d in files.values()):
        repo = re.search(rb"InstallerUrl: https://github\.com/([^/]+/[^/]+)/releases/", b"".join(files.values()))[1].decode()
        tokens["release_date"] = api("GET", f"repos/{repo}/releases/tags/{prod['version']}")["published_at"][:10]
    for k, v in tokens.items():
        files = {n: d.replace(f"${k}$".encode(), (v.upper() if k.startswith("sha256") else v).encode()) for n, d in files.items()}
    left = {t for d in files.values() for t in re.findall(rb"\$\w+\$", d)}
    if left:
        raise SystemExit(f"unfilled tokens: {left}")
    return files


def check_downloads(files):
    text = b"".join(files.values()).decode()
    pairs = re.findall(r"InstallerUrl: (\S+)\s+InstallerSha256: (\S+)", text)
    if not pairs:
        raise SystemExit("no installers in the manifest")
    for url, sha in pairs:
        with urllib.request.urlopen(url, timeout=120) as r:
            got = hashlib.file_digest(r, "sha256").hexdigest().upper()
        if got != sha:
            raise SystemExit(f"{url} is {got}, the manifest says {sha}")
        print(f"sha256 ok: {url}")


def open_pr(user, base, version, branch, title, files):
    fork = f"{user}/winget-pkgs"
    if api("GET", f"repos/{fork}/git/ref/heads/{branch}", missing_ok=True):  # left by a run that failed before the PR
        api("DELETE", f"repos/{fork}/git/refs/heads/{branch}")
    # The fork's master, not upstream's: a token without the workflow scope may not push upstream changes to .github/workflows.
    head = api("GET", f"repos/{fork}/git/ref/heads/master")["object"]["sha"]
    api("POST", f"repos/{fork}/git/refs", {"ref": f"refs/heads/{branch}", "sha": head})
    additions = [{"path": f"{base}/{version}/{n}", "contents": base64.b64encode(d).decode()} for n, d in files.items()]
    api("POST", "graphql", {"query": "mutation($i:CreateCommitOnBranchInput!){createCommitOnBranch(input:$i){commit{oid}}}",
                            "variables": {"i": {"branch": {"repositoryNameWithOwner": fork, "branchName": branch}, "expectedHeadOid": head,
                                                "message": {"headline": title}, "fileChanges": {"additions": additions}}}})
    pr = api("POST", f"repos/{UPSTREAM}/pulls", {"title": title, "head": f"{user}:{branch}", "base": "master",
                                                 "body": "Submitted by the publisher's release automation."})
    print(f"submitted: {pr['html_url']}")


def main():
    package, submit = sys.argv[1], "--submit" in sys.argv
    prod = json.loads((PACKAGES / package / "envs.json").read_text())["prod"]
    version, files = prod["version"], render(HERE / package, prod)
    winget_id = min(files, key=len).removesuffix(".yaml")
    base = "manifests/{}/{}".format(winget_id[0].lower(), winget_id.replace(".", "/"))

    names = [d["name"] for d in api("GET", f"repos/{UPSTREAM}/contents/{base}")]
    published = [n for n in names if re.fullmatch(r"\d+(\.\d+)*", n)]  # a sub-package is a folder here too
    last = max(published, key=lambda v: [int(x) for x in v.split(".")])
    found = {n: api("GET", f"repos/{UPSTREAM}/contents/{base}/{last}/{n}", missing_ok=True) for n in files}  # None: a new file
    olds = {n: base64.b64decode(f["content"]) if f else b"" for n, f in found.items()}
    for name, data in files.items():
        old = olds[name]
        if b"\r\n" in (old or b"".join(olds.values())):  # keep the line endings winget-pkgs has; ours are LF for yamllint
            files[name] = data.replace(b"\n", b"\r\n")
        print("\n".join(difflib.unified_diff(old.decode().splitlines(), data.decode().splitlines(),
                                             f"{last}/{name}", f"{version}/{name}", lineterm="", n=0)))
    check_downloads(files)
    if version in published:
        print(f"{winget_id} {version} is already in winget")
        return
    if not submit:
        print("dry run: nothing submitted")
        return

    user, prefix = api("GET", "user")["login"], f"New version: {winget_id} version "
    branch, title = f"{winget_id}-{version}", prefix + version
    ours = api("GET", f"repos/{UPSTREAM}/pulls?state=all&head={user}:{branch}")
    if not ours:
        open_pr(user, base, version, branch, title, files)
    elif ours[0]["state"] == "closed" and not ours[0]["merged_at"]:
        raise SystemExit(f"{ours[0]['html_url']} was closed without merging: read its labels and comments")
    else:
        print(f"already submitted: {ours[0]['html_url']} ({ours[0]['state']})")

    # Updates merge in about 2 hours, so an unmerged previous one means winget-pkgs stopped taking our versions.
    prs = api("GET", f"search/issues?q=repo:{UPSTREAM}+is:pr+author:{user}+in:title+{winget_id}&sort=created&order=desc")["items"]
    previous = next((p for p in prs if p["title"].startswith(prefix) and p["title"] != title), None)
    if previous and not previous["pull_request"]["merged_at"]:
        raise SystemExit(f"this version is submitted, but the previous one never merged: {previous['html_url']}")


if __name__ == "__main__":
    main()
