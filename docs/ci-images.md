# Images from a native GitHub runner

Code-changing push/PR runs build and smoke-test on standard `ubuntu-24.04`,
without publishing containers or uploading artifacts. Proven documentation-only
changes run the lightweight checks described below. If your workstation is ARM and
your k3s node is AMD64, a manual workflow can export the verified AMD64 images
without local emulation.

```bash
gh workflow run validate.yml --repo 4alvit/cisco-home-telephony \
  --ref main -f export_images=true
gh run list --repo 4alvit/cisco-home-telephony --workflow validate.yml --limit 5
```

Select the run you created. Inspect `headSha`, `event`, `headBranch` and
`conclusion` with `gh run view RUN_ID --json headSha,event,headBranch,conclusion`.
Require the expected commit, `workflow_dispatch`, `main` and `success`.
Do not use binaries from an unreviewed PR or another fork.

```bash
umask 077
mkdir -p .local/ci-images
gh run download RUN_ID --repo 4alvit/cisco-home-telephony \
  --name verified-amd64-images-COMMIT_SHA --dir .local/ci-images
cd .local/ci-images
# Linux; on macOS, use shasum -a 256 instead of sha256sum.
sha256sum -c SHA256SUMS
cat source.json
docker load --input asterisk-amd64.tar.gz
docker load --input tftp-amd64.tar.gz
docker image inspect cisco-home-ci/asterisk:22.11.0 cisco-home-ci/tftp:bookworm
```

Match `source.json` to the run/commit and `images.json` to the imported image IDs
and `linux/amd64` architecture. Artifacts contain no home configuration, firmware
or secrets. The `cisco-home-ci/*` tags are local: retag them for your registry
before pushing, following the [deployment runbook](k3s-deployment.md). Use the
resulting registry digests in k3s, not image IDs or mutable tags.

## TFTP-only export

For the permanent profile service, select `export_target=tftp`. The workflow
still runs the complete validation suite, including real TFTP transfers and
isolated firewall checks, but exports only the TFTP image:

```sh
gh workflow run validate.yml --repo 4alvit/cisco-home-telephony \
  --ref main -f export_images=true -f export_target=tftp
# Verify the successful run and exact source commit as described above.
mkdir -p .local/ci-tftp
gh run download RUN_ID --repo 4alvit/cisco-home-telephony \
  --name verified-tftp-amd64-COMMIT_SHA --dir .local/ci-tftp
cd .local/ci-tftp
shasum -a 256 -c SHA256SUMS
cat source.json
docker load --input tftp-amd64.tar.gz
docker image inspect cisco-home-ci/tftp:bookworm
cd ../..
```

Compare the loaded configuration ID and `linux/amd64` platform with
`image.json`. Publish to the reviewed registry and use its immutable manifest
digest in the private site's `tftp_image`; a Docker configuration ID is not a
deployment digest. The TFTP archive is limited to 150 MiB and retained for one
day. It contains the server and fixed access policy, with no phone profiles,
credentials, wallpapers or Cisco firmware.

Follow the [daily profile service runbook](daily-phone-boot.md) to render the
private inventory, migrate the firewall and apply `--profiles-only`. This mode
does not deploy the Asterisk or voice images built during validation.

## Voice runtime export

Select `export_target=voice` when dispatching a voice update. The default
`export_target=pbx` exports Asterisk and TFTP; a run exports only one family
while still building and checking all three images. The voice artifact is
`verified-voice-amd64-COMMIT_SHA`. Download it to a different private directory
so its provenance and checksums cannot overwrite the PBX export:

```sh
gh workflow run validate.yml --repo 4alvit/cisco-home-telephony \
  --ref main -f export_images=true -f export_target=voice
mkdir -p .local/ci-voice
gh run download RUN_ID --repo 4alvit/cisco-home-telephony \
  --name verified-voice-amd64-COMMIT_SHA --dir .local/ci-voice
cd .local/ci-voice
shasum -a 256 -c SHA256SUMS
cat source.json
docker load --input voice-amd64.tar.gz
docker image inspect cisco-home-ci/voice:pilot
```

Require the same successful-run checks above. Compare the loaded image's
configuration ID, operating system and architecture with `image.json`. The
configuration ID is **not** the registry manifest digest required by
`render_voice_job.py --voice-image`. Obtain that digest from the destination
registry, or from the verified image manifest imported into the node's
container runtime. Keep the source commit, artifact checksum and resulting
manifest digest together in private deployment records.

The voice archive uses gzip level 9 and has a 250 MiB export limit. The PBX
pair has a 400 MiB export limit. Exporting one family keeps a single run below
400 MiB; old artifacts from other runs still consume storage. These are workflow
guards, not additional GitHub storage allowances. A successful image smoke
checks dependencies and synthetic media with networking disabled; it does not
prove that a live phone or Home Assistant pipeline works. Follow the separate
[voice pilot runbook](voice-k3s.md) for runtime and device acceptance.

## Optional wake image export

The wake runtime has its own workflow because it layers private-model staging
over the manual voice image. It rebuilds that base image independently because
the workflows use separate runners. This avoids an artifact handoff dependency
and its storage quota use; it is not a claim that rebuilding is always faster.
In [the PR #72 wake run](https://github.com/4alvit/cisco-home-telephony/actions/runs/41042971500),
the base step took 38 seconds, while the corresponding step in
[the image run](https://github.com/4alvit/cisco-home-telephony/actions/runs/41042971406)
took 75 seconds. Pull and cache conditions affect those timings. Before adding
a handoff, measure both warm and cold builds, transfer overhead and artifact
retention under the intended runner configuration. Dispatch the wake workflow's
single `export_image` input:

```sh
gh workflow run voice-wake.yml --repo 4alvit/cisco-home-telephony \
  --ref main -f export_image=true
gh run list --repo 4alvit/cisco-home-telephony --workflow voice-wake.yml --limit 5
```

Download the `verified-voice-wake-amd64-COMMIT_SHA` artifact into another fresh
private directory and verify it like the voice export: `SHA256SUMS`,
`source.json`, the configuration ID in `image.json`, `linux/amd64`, and a receipt
whose `smoke_passed` is true with `private_models_included` false. The archive is
`voice-wake-amd64.tar.gz`, and the workflow refuses a total at or above 350 MiB.
It contains public code only; wake models stay in the private volume described
in [the wake runtime guide](voice-wake-runtime.md). Exporting a wake image does
not replace the gateway or TFTP artifacts already installed.

For an internal HTTP registry, avoid changing the Docker daemon by extracting
the `.tar.gz` and using `skopeo copy --dest-tls-verify=false
docker-archive:/absolute/path/asterisk-amd64.tar
docker://YOUR_REGISTRY/cisco-home/asterisk:22.11.0`. Apply this TLS exception only
to the verified internal registry. Check registry manifest/config digests and
architecture after transfer.

Export is disabled by default, limited to 400 MiB with one-day retention.
Artifact storage has a separate shared quota: free runner minutes do not imply
unlimited storage. After downloading and verifying, delete only your run's
artifact in GitHub Actions. The first home deployment artifact was deleted after
both images had been transferred and verified.


## Runtime image security qualification

The manual voice image, its optional wake child and the Asterisk image scan the
**finished image**, including all discovered OS and language packages, with
pinned Trivy 0.74.0.
`scripts/verify_voice_security.py` rejects every HIGH/CRITICAL language finding,
every HIGH/CRITICAL OS finding with a distributor fix, incomplete inventories,
and a remaining runtime `pip` installation. It also requires Debian 13, the
exact reviewed multimedia/security packages, and the absence of Mbed TLS 2.x.
Both the default `voice` profile and the `asterisk` profile require Debian and
Python package inventories and apply the same vulnerability rules. The PBX
profile additionally requires exactly one upstream Pillow 13.0.0 package and
rejects a remaining Debian Pillow copy. Full JSON and CycloneDX SBOMs remain
available as CI artifacts even when the gate fails.
Passing this gate does **not** mean an image has no reported vulnerabilities.

### Supported multimedia dependency closure

The runtime upgrade for [issue #48](https://github.com/4alvit/cisco-home-telephony/issues/48)
uses official Debian 13 (`trixie`) bases and the signed Debian package snapshot
`20261216T000000Z`. The manual voice image retains Python 3.12 and its existing
hash-locked wheels; the wake image inherits that base. Asterisk is compiled and
run on the same Debian distribution, whose system Python is 3.13. TFTP has no
multimedia dependency and retains its independent Bookworm base and tag.

The voice and Asterisk final stages apply one additional pinned upgrade:
`zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1` from the signed Debian security snapshot
`20261107T160000Z`. [DSA-6613-1](https://security-tracker.debian.org/tracker/DSA-6613-1)
fixes CVE-2026-76844 and CVE-2026-85091. This temporary source is used only for
that exact package, then removed; the original snapshot and all other package
pins stay unchanged. The `zlib-security.snapshot` image label records the extra
input. APT still verifies Release signatures and package hashes, with the same
bounded mirror fallback policy. Both security profiles require the fixed zlib
version, release and epoch in the finished image inventory.

The snapshot also carries [DSA-6682-1](https://security-tracker.debian.org/tracker/DSA-6682-1),
which fixes CVE-2026-107494 and CVE-2026-124709, two QUIC denial-of-service bugs
in OpenSSL 3.5, and the ffmpeg 7.1.6 security upload that fixes the 67 distinct
CVE-2026-1252xx findings the scanner reported against 7.1.5. The three affected
OpenSSL packages (`openssl`, `libssl3t64`, `openssl-provider-legacy`) are one
source upload that must move together, so both runtime stages install all three
at `3.5.10-1~deb13u1` and check each resulting version with `dpkg-query`.
Because the reviewed snapshot now serves the fixed versions, the earlier
isolated OpenSSL upgrade source is gone; one signed snapshot remains the only
package index source. The snapshot move also raised `ffmpeg` to
`7:7.1.6-0+deb13u1`, replacing the vulnerable `7.1.5` the previous snapshot
served.

The main snapshot's security suite also carries
[DSA-6657-1](https://security-tracker.debian.org/tracker/DSA-6657-1), which fixes
CVE-2026-124851. Both runtime stages pin `libzstd1=1.5.7+dfsg-1+deb13u1`, so the
reviewed snapshot cannot silently keep the older library, and both security
profiles require that exact version in the finished image inventory.

On 2026-12-13 the reviewed snapshot moved off `20261206T000000Z`. The scanner
reported two distributor-fixed HIGH findings against the earlier archive, both
unfixable from it because it predates the uploads: CVE-2026-136270
(`OUTPUT_CHARSET` privilege escalation in glibc) fixed
by [DSA-6693-1](https://security-tracker.debian.org/tracker/DSA-6693-1) at
`libc6`/`libc-bin` `2.41-12+deb13u6`, and CVE-2026-143951 (forged D-Bus reply
in libdbus) fixed by
[DSA-6692-1](https://security-tracker.debian.org/tracker/DSA-6692-1) at
`libdbus-1-3` `1.16.6-0+deb13u1`. No snapshot date before those uploads can
offer those versions, so the fix is a newer reviewed archive rather than a
suppression. Every package pin listed below still resolves to the same
identity from the new date, and the finished images are re-qualified by the same
scanner gate.

### Keeping the reviewed date current

`Debian snapshot cadence` (`.github/workflows/debian-snapshot-cadence.yml`) runs
weekly and on demand, with no scheduler outside the repository. It performs the
measurement that this section describes and nothing else: it reads the
`trixie-security` binary-amd64 `Packages` index at the reviewed date and from the
live security archive, lists the binaries that moved, keeps the ones the images
install, and asks whether a snapshot date serves every fixed version the reviewed
date lacks. Installed means what the images install: the base image's own package
list plus apt's resolution of the final stage's install line against the reviewed
archive, so a newly fixed dependency of `ffmpeg` is covered and a binary no image
carries is not. Advisory identifiers are attached from the Debian security
tracker's advisory list, but they never decide anything; the index diff does.

The run is a no-op when nothing installed moved, and prints one line naming the
diff it computed. When a bump is warranted it moves the date in every place the
date lives and opens one draft pull request whose body carries the archive
evidence. The workflow builds and scans nothing: that pull request's own
`images`, `build`, `Wake gate` and `validate` jobs are the verification, and they
re-qualify all three images exactly as a hand-made bump would. The cadence never
merges, never pushes to `main`, and changes no pin. If a pinned version stops
resolving at the candidate date it stops and reports instead of widening the
change, because re-reviewing a pin is a human decision.

Weekly is a floor, not a guarantee: GitHub starts scheduled runs when its queue
allows, and this repository's weekly CodeQL job has started 12-14 hours after its
cron on every run so far. A weekly run bounds the window in which a new DSA
reddens unrelated pull requests but does not close it: DSA-6693-1 and DSA-6692-1
were published on 2026-12-08 and the gate went red on 2026-12-13, five days the
next cadence run would not have avoided. The measurement also depends on the snapshot service having ingested the
upload; when it has not, the run reports that and stays quiet.

The cadence replaces the reviewed date wherever it appears in a tracked file, so
a historical note records the date a move left, never the date it moved to;
repeating the current date in prose would make the next run rewrite the record.

Run the same measurement by hand with `python3 scripts/debian_snapshot_cadence.py
--verbose`; it reads the archive, resolves the installed sets in the two base
images with Docker, and prints the diff without touching a file unless `--write`
is given.

Build helpers resolve each official base tag to a digest before building and
print that exact input. The runtime image labels retain the base reference and
package-snapshot date. For a repeat build, supply the recorded
`PYTHON_IMAGE`, `ASTERISK_DEBIAN_IMAGE` and `TFTP_DEBIAN_IMAGE` digest references.
Do not reuse a Bookworm digest for the Trixie voice or Asterisk build. Updating
the package snapshot, base digest or Python locks is a dependency change that
requires the same final-image qualification again.

The Asterisk and voice builds use local APT mirror lists for that exact snapshot.
Each list prefers `snapshot.debian.org` over HTTPS and falls back to
`snapshot-cloudflare.debian.org` over HTTPS when an individual file fails. A third
entry permits only binary package payloads from the corresponding official pool:
`https://deb.debian.org/debian/` or `https://deb.debian.org/debian-security/`, with
metadata `priority:3 type:deb`. Debian and Debian Security have separate lists.
Indexes still come exclusively from the fixed snapshot; the pool cannot change
the selected versions, archive or suite. This uses APT's
[documented mirror transport](https://manpages.debian.org/trixie/apt/apt-transport-mirror.1.en.html),
with tab-separated priorities and its `type:deb` filter. APT uses the package's
existing relative filename and checks its size and hashes from the authenticated
snapshot index. No rolling package index or new signing key is added.
Asterisk first installs its CA bundle from the signed primary
snapshot over HTTP with six download retries, then enables the HTTPS lists and
reduces retries to two. Voice uses two retries from the start; TFTP keeps six
because it has no mirror list. APT exhausts retries on the current mirror before
trying another, so two retries reach fallback sooner than six; this
ordering is explicit in [APT's failure handler](https://github.com/Debian/apt/blob/3.0.3/apt-pkg/acquire-worker.cc#L647-L725).
Connection/data inactivity timeouts remain 30 seconds; the CI job timeout still
bounds the whole build. Asterisk and voice disable HTTP/HTTPS pipelining to reduce
concurrent requests within each APT transport; TFTP keeps its existing behavior.
This is a bounded mitigation, not evidence that pipelining caused the observed
503 responses or a guarantee that upstream outages are resolved. The setting
uses the [documented pipeline option](https://manpages.debian.org/trixie/apt/apt-transport-http.1.en.html).
PBX build stages run sequentially and
reuse their normal cache to reduce concurrent archive downloads. If both snapshot
mirrors cannot supply an index, the build still fails. A package also fails if
neither snapshot mirror nor the ordinary pool has the exact indexed bytes;
older versions may have been removed from the ordinary pool. The payload-only
fallback does not cover the earlier CA bootstrap or relax verification.

Asterisk and voice also cap HTTP/HTTPS downloads at `1000` KiB/s using
`Acquire::http::Dl-Limit` and `Acquire::https::Dl-Limit`. APT additionally uses
one worker per transport when a download limit is set, reducing simultaneous
downloads across mirrors. This reduces bursts; it does not guarantee a maximum
number of requests per second or resolve every upstream failure. See the
[APT transport documentation](https://manpages.debian.org/trixie/apt/apt-transport-http.1.en.html)
and [worker selection](https://github.com/Debian/apt/blob/3.0.3/apt-pkg/acquire.cc#L475-L499).
The same cap was suggested in [Debian's snapshot rate-limit report](https://bugs.debian.org/cgi-bin/bugreport.cgi?bug=977653),
but that historical guidance is not a statement of today's service limits.

APT 3.0.3 already includes [Retry-After handling and jitter](https://salsa.debian.org/apt-team/apt/-/merge_requests/383).
Leave them enabled: `Retry-After: 0` still retains exponential backoff and jitter,
with the first two retry delays at one second and two to three seconds. APT can
label a 503 response carrying that header `TooManyRequests`; the label alone
does not prove an HTTP 429 response or a rate-limit violation. See the
[header parser and response handler](https://github.com/Debian/apt/blob/3.0.3/methods/basehttp.cc)
and the failure handler linked above. TFTP's download policy remains unchanged.

The image qualification runs `tests/apt_network_probe.py` inside the built voice
image to check the exact APT 3.0.4 behavior against a synthetic loopback server.
It runs as the non-root application user with external networking disabled and
only a small writable temporary filesystem. A macOS host does not supply this
Linux APT runtime, so local configuration tests do not establish a runtime pass;
that claim requires the isolated image step to succeed.
The step rejects APT versions other than `3.0.4`. Upgrading APT requires reviewing
and rerunning the probe and updating that expected version in the workflow.

The probe also runs ordinary `apt-get update` and `apt-get download` against a
small, signed synthetic repository. Its public test key and signed index are
embedded in the probe; the temporary signing key was discarded. Each case has
private sources, trusted-key directories, package lists and state, with no
package installation or unsigned-repository exception. The checks require that
an index outage never reaches the payload-only pool, a package can fall back
after snapshot failure, a same-size corrupt package is rejected, and an altered
signed index prevents downloading. The original throttle, retry and hash checks
remain separate. These loopback tests verify transport and trust behavior, not
the continuing availability of an external mirror.

The reviewed package identities are:

- `ffmpeg=7:7.1.6-0+deb13u1`.
- `libmbedcrypto16=3.6.6-0.1~deb13u1`.
- `libbrotli1=1.1.0-2+deb13u1`.
- `libexpat1=2.9.0-1~deb13u1`.
- `libssh-4=0.11.5-0+deb13u1`.
- `libssl3t64=3.5.10-1~deb13u1`.
- `openssl=3.5.10-1~deb13u1`.
- `openssl-provider-legacy=3.5.10-1~deb13u1`.
- `zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1` (security snapshot `20261107T160000Z`).
- `openssl`, `libssl3t64`, `openssl-provider-legacy` at `3.5.10-1~deb13u1`
  ([DSA-6682-1](https://security-tracker.debian.org/tracker/DSA-6682-1), carried
  by the reviewed snapshot).

The reviewed snapshot must carry the same or newer versions than the base image
already ships. The pinned install does not allow downgrades: APT aborts with
`Packages were downgraded and -y was used without --allow-downgrades`, because a
pin older than the base would revert a published security fix. That abort means
the snapshot is behind the base and has to move forward; it is not a reason to
pass the flag. `scripts/verify_voice_security.py` still rejects any version other
than the listed ones.

This replaces the unsupported Bookworm Mbed TLS branch with the supported
distribution dependency; it does not delete shared libraries to make a scan
smaller. Debian's [CVE-2025-47917 record](https://security-tracker.debian.org/tracker/CVE-2025-47917)
tracks the affected Bookworm branch and the Trixie fix. Debian publishes the
distribution's support period in its [Trixie release information](https://www.debian.org/releases/trixie/).
Mbed TLS 3.6 is an upstream LTS branch with support promised through at least
March 2027 in the [upstream release policy](https://github.com/Mbed-TLS/mbedtls/blob/development/BRANCHES.md).
Recheck that branch and Debian's package-specific support before then; a
distribution's overall lifetime does not guarantee support for every package.

The baseline at `7c167c1` contained 298 Debian packages in each voice image and
used `ffmpeg → libavformat59 → librist4 → libmbedcrypto7 2.28.3-1`.
Compare the complete baseline and replacement package inventories, not just
vulnerability totals: additions, removals, ABI package renames and version
changes all matter. The exact candidate run's JSON, CycloneDX SBOM and gate
summary are the release evidence. A passing scan does not replace review of
remaining unfixed findings, and package-finding counts are not unique-CVE
counts.

The shared final-image media contract exercises actual MP3, AAC, Ogg Vorbis,
Ogg Opus, FLAC and PCM WAV decoding, `ffprobe` duration/metadata, seeking and
radio gain filters in a network-disabled container. Existing voice-codec,
artwork-rejection and ONNX/import checks remain required. The native Asterisk
fixture also checks registration, real media and exact fresh-dialog intercom
redirect behavior; it never calls household devices. No live deployment is
part of this qualification.

### PBX image processing and auditable Pillow installation

The first Trixie PBX candidate still used Debian `python3-pil` 11.1.0. Its scan
reported six CRITICAL Pillow findings without a distributor fixed version.
The OS-only rule therefore passed, but the candidate was not accepted:
upstream fixes were already available. The PBX now uses Pillow 13.0.0, matching
the voice runtime's reviewed version. For example, upstream identifies 13.0.0
as the fix for the
[multi-frame storage vulnerability](https://github.com/python-pillow/Pillow/security/advisories/GHSA-v9pv-5gc8-w2m6)
and the
[scaled JPEG decoder vulnerability](https://github.com/python-pillow/Pillow/security/advisories/GHSA-8g5g-8vmr-9782).
A missing distributor fix is not permission to ignore an available, compatible
application dependency update.

[`containers/asterisk/pillow.lock`](../containers/asterisk/pillow.lock) pins the
CPython 3.13 Linux AMD64 and ARM64 binary wheels by SHA-256. A separate build
stage uses the same Debian Python interpreter to install that locked package
into its standard platform-library directory. Only the staged Pillow runtime
is copied into the final image; `pip`, `ensurepip` and the Debian `python3-pil`
package are absent. Runtime users do not need a virtual environment, an
activation command, or a `PYTHONPATH` override.

Keep the wheel's `dist-info`, `RECORD` and package metadata. They make the
actual installed Pillow version auditable and discoverable in the full-image
language inventory; copying only native extension files would hide part of the
dependency evidence. The security gate requires that inventory and rejects an
old or duplicate Pillow installation. Binary installation and a green scan
still require the final-image behavior checks.

The shared media contract imports the shipped image adapters and exercises
real synthetic PNG and JPEG data through them. It checks EXIF orientation,
resizing, PNG output, removal of EXIF/ICC metadata, and rejection of an
unsupported format. It also verifies Pillow 13.0.0 metadata and absence of
runtime installers. Phone transport is replaced with an in-process test
capture; no HA request, screen update, call or speaker action occurs. Audio
codec, `ffprobe`, filter, artwork-isolation and wake inference checks remain
required alongside these image checks.

The CycloneDX report describes the scanner's discovered dependency inventory.
Custom compiled Asterisk and its Opus module also need their pinned source,
build provenance and native smoke evidence: absence of a component from a
package scanner is not evidence that the component has no vulnerabilities.

### Historical Bookworm qualification

The 2026-10-24 review of `v0.1.0-beta.21` examined wake image configuration
`sha256:e7509a4e8a039f13a1010658c0dd918c154215922cb5bd9582315e3a50b1f87c`
from source `2f64ffbb2b74d89a0256b7742a5df3c39438aea5`. Its complete scan
reported seven fixable HIGH OS package findings. The subsequent Bookworm build
used the 2026-10-24 Debian snapshot and explicitly installed:

- `libbrotli1=1.0.9-2+deb12u1`: CVE-2026-111497.
- `libexpat1=2.5.0-1+deb12u5`: CVE-2025-59375 and CVE-2026-77214.
- `libssh-gcrypt-4=0.10.6-0+deb12u3`: CVE-2026-0966, CVE-2026-3731,
  CVE-2026-59847 and CVE-2026-59850.

The old image also contained pip 25.0.1 with outdated vendored packages that
its scan did not enumerate separately. Image inspection found certifi
2024.8.30, msgpack 1.1.0 and setuptools 70.3.0. Updating application locks alone
would leave these copies behind. The build now downloads the official pip
26.2.2 wheel using a fixed URL and SHA-256, removes any existing global pip
**before** loading that wheel, installs hash-locked binary dependencies, runs
`pip check`, and removes the temporary wheel and `ensurepip`. The helper uses an
isolated Python interpreter and does not inherit `PYTHONPATH` or `PYTHONHOME`.
It supports both the original Python base with pip and the pip-free manual
image inherited by the wake child. No installer is required to run the shipped
application; rebuilding the image is the supported dependency-update path.
The existing network-disabled, non-root image smokes verify dependency versions,
application imports, media decoding and removal of all build-only installers.

### Remaining critical OS findings in the reviewed beta.21 image

These eight findings are retained in the full report. The following disposition
is specific to the examined image and current voice call paths; it is neither a
scanner suppression nor a claim that arbitrary use of its bundled tools is safe.
Recheck the new image and distributor advisories before each release:

- [CVE-2023-6879](https://security-tracker.debian.org/tracker/CVE-2023-6879),
  `libaom3`: multithreaded AV1 encoding with a resolution change. The voice
  pipeline decodes audio and does not encode AV1. Debian lists the Bookworm
  update as a minor issue without a DSA.
- [CVE-2026-58016](https://security-tracker.debian.org/tracker/CVE-2026-58016),
  `libglib2.0-0`: malformed GDBus introspection XML. The voice application does
  not use GDBus; Debian postpones the Bookworm update as a minor issue.
- [CVE-2025-47917](https://security-tracker.debian.org/tracker/CVE-2025-47917),
  `libmbedcrypto7`: certificate-writing name conversion. The application uses
  Python OpenSSL for TLS and does not call the Mbed TLS certificate writer.
  Debian marks this source package end-of-life in Bookworm: its continued
  presence is a maintenance risk that the security gate cannot fix by upgrading
  to an unavailable distributor package. The supported replacement is tracked
  separately in [issue #48](https://github.com/4alvit/cisco-home-telephony/issues/48).
- [CVE-2026-34873](https://security-tracker.debian.org/tracker/CVE-2026-34873)
  and [CVE-2026-34875](https://security-tracker.debian.org/tracker/CVE-2026-34875),
  `libmbedcrypto7`: upstream describes affected newer Mbed TLS series for
  [TLS 1.3 resumption](https://mbed-tls.readthedocs.io/en/latest/security-advisories/mbedtls-security-advisory-2026-03-client-impersonation-while-resuming-tls13-session/)
  and [FFDH export](https://mbed-tls.readthedocs.io/en/latest/security-advisories/mbedtls-security-advisory-2026-03-ffdh-buffer-overflow/).
  The examined Debian package is 2.28.3, outside those stated version ranges;
  retain the distro findings and this version discrepancy rather than
  silently overriding the scanner. Neither operation is an application path.
- [CVE-2025-7458](https://security-tracker.debian.org/tracker/CVE-2025-7458),
  `libsqlite3-0`: crafted SQL with an overflowing ORDER BY clause. Gateway
  components use SQLite for local state; they do not expose a raw SQL input.
  This is not a claim that the library is unused. Debian listed the Bookworm
  issue as minor without a DSA.
- [CVE-2026-6653](https://security-tracker.debian.org/tracker/CVE-2026-6653),
  `libxml2`: internal DTD/entity processing. Voice playback explicitly selects
  MP3, Ogg or FLAC demuxing, permits only the FFmpeg `pipe` protocol and does
  not auto-detect XML playlists. Debian postpones the Bookworm update.
- [CVE-2023-45853](https://security-tracker.debian.org/tracker/CVE-2023-45853),
  `zlib1g`: Debian states that the affected MiniZip contribution is not built
  from its zlib source package. The raw package finding remains visible.

The reviewed image also has unfixed HIGH OS findings, retained without severity
filtering. A future reachable vulnerability, newly available security update or
expanded application use of these libraries requires another review; this dated
list is not a permanent exception. These software checks do not replace the
separate phone, audio, restart and rollback acceptance in
[release hold #46](https://github.com/4alvit/cisco-home-telephony/issues/46).


### Speech decoder boundary

Compressed speech decoding admits only MP3, Vorbis, Opus and FLAC decoders and
explicitly selects the first audio stream. Video, subtitles and data are not
mapped to output. The input codec allowlist also rejects opening an attached
PNG video decoder; an actual synthetic MP3 with valid ID3 artwork tests both the
unrestricted positive control and restricted refusal while preserving speech
samples. Real MP3/Vorbis/Opus/FLAC fixtures run on the host and inside the final
voice image with networking disabled, a read-only root and no capabilities.

This narrows decoder use; it does not remove the multimedia libraries or prevent
all container-header parsing. The supported-distribution replacement above
still requires a complete vulnerability inventory. Expanding the accepted
codec set requires new fixtures and a fresh security review.

## Required pull-request checks

The required contexts are `validate`, `images` and `Wake gate`, all emitted by
GitHub Actions. `validate` holds the fast checks and usually finishes in about
three minutes; `images` builds the voice and PBX containers, scans both runtime
images, rejects actionable vulnerabilities and runs the isolated container
smokes, which takes about nine minutes whenever the pull request changes
anything an image contains. The two jobs are independent and both
are required, so a failing test is reported long before the builds finish while
a build failure still blocks the merge. An image build does still start when
the fast job fails; the next push cancels it through the workflow concurrency
group. Both jobs run for every pull request, and both workflows run on pushes
to the default branch.

Pull requests and pushes containing only ordinary documentation skip heavy steps
inside both jobs, never the required contexts themselves. Each job still reports
its result: a workflow-level `paths-ignore` filter would leave a required check
missing. The shared `scripts/change_scope.py` classifier is vendored from
`victron-venus/venus-os-ci-toolkit` at
`04d1a895fac608e5c972e49b127a1a792d7ad725`. It accepts ordinary Markdown or
reStructuredText under `docs/` and standard root documents such as `README.md`.
Source, fixture, hidden and build directories are never exempt, even when a
file has a Markdown extension; symlinks and executable/mode changes also keep
the full work. Unknown, empty or incomplete comparisons cannot grant a skip.

The repository adapter `scripts/ci_docs_scope.py` preserves its checkout and PR
ancestry checks. A PR uses the unique merge base and its complete head diff; a
push uses the complete before/after range, so a later documentation commit
cannot hide earlier code changes. Invalid PR revisions or push heads, a
mismatched checkout or ambiguous PR ancestry fail the scope step. An unknown
push base and other uncertain Git evidence request the full work. Manual dispatches always build and test everything, including
all export runs.

For an eligible documentation change, `images` skips builds, image scans and
smokes; `validate` skips dependency installation, the full test suite and shell
checks. The documentation link checker and both documentation test modules
still run without third-party dependencies. Independent CodeQL security checks
retain their existing behavior. The reduced path identifies exactly what it
skipped; it does not claim an image was built or the full suite passed.

A pull-request branch is covered by the `pull_request` event alone, so a commit
pushed to an open pull request is built once instead of once per trigger; a
branch push without a pull request starts nothing, and an explicit workflow
dispatch covers that case. The test suite holds this:
`tests/test_workflow_triggers.py` fails when a workflow triggers an unfiltered
`push` next to a pull request, and it rejects a `push` narrowed by `paths` alone
for the same reason. `tests/test_ci_job_split.py` holds the split itself: it
fails when container work reappears in `validate`, when the builds leave
`images`, when a path filter or a job-level condition could stop `images` from
reporting at all, when a container step loses its documentation-only gate, when
a Markdown-only pull request loses its link check or a test module that reads
Markdown, or when this list of required contexts drifts from the job names the
workflows actually declare. `tests/test_ci_docs_scope.py` covers the decision
itself, including every case that must keep the full work. Before the test suite,
`scripts/verify_docs_links.py` resolves every repository-local link and heading
anchor in the tracked Markdown files, so a moved file or reworded heading fails
without waiting for a build. External URLs are out of scope. The wake workflow
also always runs: its lightweight scope job compares the exact event commits
with complete Git history, then builds the optional image only when an input
changed.

For the optional wake workflow, scope uses the unique merge base on pull requests of the event's exact base
and head, and verifies that the checked-out test merge contains both. For push
updates it compares the event's before/after commits; a new branch checks the
whole tree. Renames include both removed and added paths. An explicit workflow
dispatch always builds. Missing commits, a mismatched checkout, ambiguous
history, invalid paths or an unknown event fail scope; none are treated as an
unrelated documentation update.

`Wake gate` runs after scope and build even when a dependency fails. It passes
only for successful scope plus either a successful required image build or a
proven irrelevant diff with a skipped image build. Failed/cancelled scope,
missing output, a required build that was skipped, and failed/cancelled builds
cannot produce a green gate. Documentation-only changes therefore receive a
real gate result without requiring a redundant image build.

Branch policy is managed separately in the GitHub infrastructure configuration.
Verify its live presence before enabling automatic merge: `gh pr merge --auto`
can merge immediately in an unprotected repository and is not itself a CI wait.
The policy must require these three exact contexts with strict base updates.
The review policy also requires one independent approval and approval after
the last push. The 30 October 2026 rollout connected the
[trusted PR approval caller](pr-approval.md#verified-deployment), proved an
independent review on the current PR head and restored enforcement through
Terraform. Live readback and a fresh no-change scoped plan confirmed the policy;
[the governance issue](https://github.com/4alvit/terraform-github-4alvit/issues/101)
records its completion. The maintainer keeps an
explicit bypass for recovery when Actions cannot run, so a bypassed merge is a
deliberate, auditable exception and never the normal path. Release publication
still checks the complete exact-source image run and independently verifies
exported bytes.
