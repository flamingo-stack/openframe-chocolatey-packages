# openframe-chocolatey-packages

Source of the OpenFrame Chocolatey feed: a static NuGet v3 feed built by [Sleet](https://github.com/emgarten/Sleet) from
packages mirrored from `community.chocolatey.org` plus our own (`packages/`). Agents use it as a choco source:

| env | source URL | bucket |
|---|---|---|
| dev | `https://feed.openframe.build/choco/index.json` | `shared-j62b-client-feed` |
| stage | `https://feed.openframe.miami/choco/index.json` | `shared-d8ue-client-feed` |
| prod | `https://feed.openframe.ai/choco/index.json` | `shared-4t5d-client-feed` |

The feed lives under `choco/` of each env's client feed bucket (openframe-saas-tf `services/03-shared`). The bucket is
private; the `client-feed` chart in openframe-saas-shared (`manifests/platform/client-feed`) syncs `choco/` into nginx
every 5 minutes and serves it through the platform Gateway, so a publish is live within ~5 minutes.

## Layout

- `packages.yaml`: curated community ids. Dependencies declared in each `.nuspec` are mirrored too.
- `packages/<id>/`: our own packages (nuspec + `tools/`): [`openframe-client`](packages/openframe-client) and
  [`openframe-console`](packages/openframe-console).
- `scripts/sync-community.py`: highest approved, non-prerelease version of each id from the v2 OData API
  (`IsLatestVersion` is unreliable), checked against the community `PackageHash`; follows dependencies, writes
  `downloads/` and `catalog.json`.
- `scripts/pack-own.py <env>`: packs `packages/*` as OPC zips (no `choco pack` on Linux) into `downloads/`, with the
  env's values from `packages/<id>/envs.json` filled in for `$key$` tokens.
- `scripts/render-catalog.py`: `catalog.json` to `CATALOG.md` (payload, dependencies, vendor URLs, hashes).
- `scripts/build-feed.sh <out_dir> <base_uri>`: Sleet feed from `downloads/`. `base_uri` is baked into every URL, so
  each env gets its own build.

## CI: `.github/workflows/publish.yml`

Daily, on dispatch, and on PRs and pushes to `main` that touch packages or scripts.

| job | what |
|---|---|
| `build` | sync, pack, render (`CATALOG.md` goes to the run summary), test feed for `localhost`; artifact `packages` kept 30 days |
| `test_install` | Windows, choco 2.x: installs and uninstalls `TEST_PACKAGES` from the localhost feed only |
| `publish` | `main` only, one leg per env: packs own packages for the env, builds the feed for its URL, adds `catalog.json` (`reason` per id: `curated`, `own`, `dependency of <id>`; read by the backend's package search), `gcloud storage rsync --checksums-only --delete-unmatched-destination-objects` into `gs://<bucket>/choco/` |

No secrets: `google-github-actions/auth` uses each env's WIF provider (`shared/00-wif`), and `services/03-shared` grants
only `refs/heads/main` of this repo write on the `choco/` managed folder. The bucket keeps no versions; the next publish
is the rollback.

Local run of the first three scripts: `python3 scripts/sync-community.py && python3 scripts/pack-own.py prod && python3 scripts/render-catalog.py`.

## Notes

1. Link-only: community FOSS packages embed their installer (`git.install` 66 MB, `vlc.install` 91 MB, ...).
   `link_only` in the sync downloads each URL in `legal/VERIFICATION.txt`, pairs it with the embedded file by sha256,
   drops the file and prepends a `Get-ChocolateyWebFile` with that URL and sha256 to `chocolateyInstall.ps1`; an
   installer with no matching URL fails the sync. The feed is ~6 MB; only `chocolatey` keeps `choco.exe` (no vendor
   URL, and endpoints bootstrap choco from this feed). Rewritten packages no longer match the community `PackageHash`,
   which is checked before the rewrite.
2. `7zip`, `git`, `vlc`, `notepadplusplus` are metapackages pinning `<id>.install`; agents install the metapackage id.
3. `chocolatey-core.extension` is a dependency of almost everything; without it in the feed installs fail.
4. `openframe-client` follows each env's release: `packages/openframe-client/envs.json` holds the version and sha256
   per feed (dev = QA, stage, prod) and the host that serves its download; the promote job in openframe-saas-tenant
   `release.yml` commits that env's entry, and the push publishes it. The prod package is also pushed to
   community.chocolatey.org (job `community`, key `CHOCO_API_KEY` of the `Openframe` account in the `prod` environment),
   so `choco install openframe-client` works without a source; each version pins `version=X`, so the saas-tenant
   GitHub release behind it must never be deleted. Job `winget` submits the same version to microsoft/winget-pkgs as
   `FlamingoAI.OpenFrameClient` with komac (`WINGET_TOKEN` in the `prod` environment: classic PAT with `public_repo` of
   a machine user that signed the Microsoft CLA; komac forks winget-pkgs into that account). One prod package serves
   every env: the agent takes its version from the tenant at registration.
5. Chrome pins the sha256 of an unversioned vendor MSI that Google overwrites on release; community re-publishes within a
   day, so the sync runs daily.
6. `openframe-console` (the OpenFrame Console desktop app) follows each env's frontend release the same way:
   `packages/openframe-console/envs.json` holds the openframe-oss-frontend version and the sha256 of its x64 and arm64
   setups (the release assets' GitHub digests) per feed; openframe-saas-tenant `release-openframe-frontend.yml` commits
   that env's entry. An installed app then updates itself from the environment it signs in to. The `community` job
   doesn't push it yet: its first community.chocolatey.org version is submitted by hand.
7. `chocolatey` follows the latest 2.x (`version: 2.x`, the highest approved version of that major), never plain
   `latest`: Chocolatey CLI 3.0 is a breaking release, so moving to it is a deliberate change. The backend takes the
   version and sha256 for its install and upgrade scripts from this feed's `catalog.json`.
