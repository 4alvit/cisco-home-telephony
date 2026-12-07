#!/usr/bin/env python3
"""Assemble a beta asset set from one successful main validation run.

Inputs come only from published CI evidence: the exact commit of a successful
``validate.yml`` push run on ``main``, the preserved Trivy reports and SBOMs of
both runtime images, and the committed Git tree. The script rebuilds the source
archive from that commit, re-runs the security gate over the downloaded scans,
writes ``VERIFICATION.json`` and closes with a verified ``SHA256SUMS``. It never
publishes a tag or a GitHub release; the printed asset list is what the release
step uploads.
"""

import argparse
import datetime
import gzip
import hashlib
import importlib.util
import io
import json
import re
# Subprocess calls below use argument vectors with shell=False.
import subprocess  # nosec B404
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = '.github/workflows/validate.yml'
BRANCH = 'main'
SOURCE_ASSET = 'cisco-home-telephony-source.tar.gz'
SOURCE_METADATA = 'source.json'
VERIFICATION = 'VERIFICATION.json'
SUMS = 'SHA256SUMS'
TAG_PATTERN = re.compile(r'v[0-9]+\.[0-9]+\.[0-9]+-beta\.[1-9][0-9]*\Z')
REVISION = re.compile(r'[0-9a-f]{40}\Z')
# Artifact names and members are the ones validate.yml preserves with a
# 14-day retention; the archive step copies both into the release directory.
EVIDENCE = {
    'voice': ('voice-security-evidence', 'container-trivy.json', 'container-sbom.cdx.json'),
    'asterisk': ('asterisk-security-evidence', 'asterisk-trivy.json', 'asterisk-sbom.cdx.json'),
}
GATE = None


def security_gate():
    """Load the reviewed package authority instead of duplicating its pins."""
    global GATE
    if GATE is None:
        spec = importlib.util.spec_from_file_location(
            'beta_security_gate', Path(__file__).with_name('verify_voice_security.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        GATE = module
    return GATE


def git(*arguments):
    return subprocess.run(  # nosec B603
        ['git', '-C', str(ROOT), *arguments],
        check=True, capture_output=True, timeout=180,
    ).stdout


def gh_json(*arguments):
    completed = subprocess.run(  # nosec B603
        ['gh', *arguments], capture_output=True, text=True, timeout=180,
    )
    if completed.returncode:
        raise ValueError('gh failed: ' + completed.stderr.strip())
    return json.loads(completed.stdout)


def check_run(run, *, run_id):
    """Accept only the completed, successful main push run whose commit is built."""
    if not isinstance(run, dict):
        raise ValueError('Run metadata must be an object')
    if run.get('id') != run_id:
        raise ValueError('Run metadata describes a different run')
    if run.get('status') != 'completed' or run.get('conclusion') != 'success':
        raise ValueError('The run must be a completed success')
    if run.get('path') != WORKFLOW:
        raise ValueError('The run must be the validation workflow')
    if run.get('event') != 'push' or run.get('head_branch') != BRANCH:
        raise ValueError('The run must be a push to ' + BRANCH)
    revision = run.get('head_sha')
    if not isinstance(revision, str) or not REVISION.fullmatch(revision):
        raise ValueError('The run must record a full source commit')
    attempt = run.get('run_attempt')
    if not isinstance(attempt, int) or attempt < 1:
        raise ValueError('The run must record its attempt number')
    return {'id': run_id, 'workflow': WORKFLOW, 'head_sha': revision,
            'head_branch': BRANCH, 'event': 'push', 'run_attempt': attempt}


def check_tag(tag):
    """Reject anything that is not a new beta tag in this repository."""
    if not isinstance(tag, str) or not TAG_PATTERN.fullmatch(tag):
        raise ValueError('Use a new vMAJOR.MINOR.PATCH-beta.N tag')
    if git('tag', '--list', tag).strip():
        raise ValueError('The tag already exists locally: ' + tag)
    if git('ls-remote', '--tags', 'origin', 'refs/tags/' + tag).strip():
        raise ValueError('The tag already exists on origin: ' + tag)
    return tag


def download_evidence(run_id, repository, destination):
    """Fetch every preserved artifact and reject an unexpected member set."""
    for profile, (artifact, *members) in EVIDENCE.items():
        target = destination / profile
        target.mkdir(parents=True, exist_ok=False)
        completed = subprocess.run(  # nosec B603
            ['gh', 'run', 'download', str(run_id), '--repo', repository,
             '--name', artifact, '--dir', str(target)],
            capture_output=True, text=True, timeout=600,
        )
        if completed.returncode:
            raise ValueError('Cannot download ' + artifact + ': '
                             + completed.stderr.strip())
        found = sorted(str(path.relative_to(target)) for path in target.rglob('*')
                       if path.is_file())
        if found != sorted(members):
            raise ValueError('Unexpected members in ' + artifact + ': '
                             + ', '.join(found))
    return {profile: destination / profile / members[0]
            for profile, (_artifact, *members) in EVIDENCE.items()}


def committed_files(revision):
    """Read every committed regular file, refusing symlinks and submodules."""
    entries = tree_entries(revision)
    if not entries:
        raise ValueError('The source commit has no files')
    for name, (mode, kind, _object_id) in entries.items():
        if kind != 'blob' or mode not in ('100644', '100755'):
            raise ValueError('The source commit contains a non-regular entry: ' + name)
    ordered = sorted(entries.items())
    query = ''.join(entry[2] + '\n' for _name, entry in ordered).encode()
    completed = subprocess.run(  # nosec B603
        ['git', '-C', str(ROOT), 'cat-file', '--batch'], input=query,
        capture_output=True, timeout=300,
    )
    if completed.returncode:
        raise ValueError('Cannot read the committed blobs: '
                         + completed.stderr.decode('utf-8', 'replace').strip())
    payload = completed.stdout
    position = 0
    files = {}
    for name, (mode, _kind, object_id) in ordered:
        header_end = payload.index(b'\n', position)
        header = payload[position:header_end].decode('ascii').split()
        if len(header) != 3 or header[0] != object_id or header[1] != 'blob':
            raise ValueError('Unexpected blob header for ' + name)
        start = header_end + 1
        size = int(header[2])
        files[name] = (mode, payload[start:start + size])
        position = start + size + 1
    return files


def archive_bytes(revision):
    """Build a reproducible tar.gz: fixed modes, owner, mtime and gzip header."""
    prefix = 'cisco-home-telephony-' + revision[:7] + '/'
    files = committed_files(revision)
    compressed = io.BytesIO()
    with gzip.GzipFile(fileobj=compressed, mode='wb', mtime=0, filename='') as output:
        with tarfile.open(fileobj=output, mode='w') as archive:
            for name, (mode, data) in sorted(files.items()):
                member = tarfile.TarInfo(prefix + name)
                member.size = len(data)
                member.mode = 0o755 if mode == '100755' else 0o644
                member.mtime = 0
                member.uid = member.gid = 0
                member.uname = member.gname = ''
                archive.addfile(member, io.BytesIO(data))
    return compressed.getvalue()


def tree_entries(revision):
    """Map every committed path to its mode, kind and blob object id."""
    entries = {}
    for record in git('ls-tree', '-r', '-z', revision).split(b'\0'):
        if not record:
            continue
        metadata, separator, path = record.partition(b'\t')
        if not separator:
            raise ValueError('Malformed tree record')
        mode, kind, object_id = metadata.split(b' ')
        entries[path.decode('utf-8')] = (mode.decode('ascii'),
                                         kind.decode('ascii'),
                                         object_id.decode('ascii'))
    return entries


def verify_archive(payload, revision):
    """Prove the archive is exactly the committed tree, byte for byte and mode for mode."""
    prefix = 'cisco-home-telephony-' + revision[:7] + '/'
    expected = committed_files(revision)
    seen = {}
    with tarfile.open(fileobj=io.BytesIO(payload), mode='r:gz') as archive:
        for member in archive.getmembers():
            if member.isdir():
                continue
            if not member.isfile() or member.name == 'pax_global_header':
                raise ValueError('Only committed regular files belong in the archive')
            if not member.name.startswith(prefix):
                raise ValueError('Unexpected archive prefix: ' + member.name)
            name = member.name[len(prefix):]
            entry = expected.get(name)
            if entry is None:
                raise ValueError('The archive adds an untracked path: ' + name)
            if name in seen:
                raise ValueError('The archive repeats a path: ' + name)
            mode, data = entry
            expected_mode = 0o755 if mode == '100755' else 0o644
            handle = archive.extractfile(member)
            archived = handle.read() if handle else b''
            if member.mode & 0o777 != expected_mode or member.mtime != 0:
                raise ValueError('Unexpected file metadata for ' + name)
            if archived != data:
                raise ValueError('The archive differs from the committed blob: ' + name)
            seen[name] = True
    missing = sorted(set(expected) - set(seen))
    if missing:
        raise ValueError('The archive omits committed files: ' + ', '.join(missing[:5]))
    return len(seen)


def exact_package_versions():
    """Render every reviewed Debian pin with its epoch, as the finished image must carry it."""
    gate = security_gate()
    return {name: '{}:{}-{}'.format(gate.EXACT_EPOCHS.get(name, 0), version, release)
            if gate.EXACT_EPOCHS.get(name, 0) else '{}-{}'.format(version, release)
            for name, (version, release) in gate.EXACT_PACKAGES.items()}


def scan_image(report, *, profile):
    """Re-run the reviewed gate so a scan that would block CI cannot ship as evidence."""
    gate = security_gate()
    result = gate.verify(report, profile=profile)
    if not result['passed']:
        raise ValueError('Scan blocks delivery for ' + profile + ': '
                         + '; '.join(result['blocking_findings'][:5]))
    metadata = report.get('Metadata') or {}
    return {
        'image_id': metadata.get('ImageID'),
        'reference': metadata.get('Reference') or metadata.get('RepoTags'),
        'operating_system': result['operating_system'],
        'size_bytes': metadata.get('Size'),
        'package_counts': result['package_counts'],
        'findings': result['all_severity_counts'],
        'unfixed_os_high_critical': len(result['unfixed_os_high_critical']),
        'security_gate': 'profile ' + profile + ': blocking findings none',
        'gate_scope': result['scope'],
    }


def verification_document(*, revision, tag, run, reports, assets):
    """Describe the beta from scan evidence, not from the release notes."""
    images = {profile: scan_image(report, profile=profile)
              for profile, report in sorted(reports.items())}
    return {
        'schema': 1,
        'at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
        'source': revision,
        'tag': tag,
        'run': run,
        'scope': ('Source-bound beta from one successful validation run: the complete '
                  'committed source archive, both runtime-image security scans and SBOMs, '
                  'and the verified asset hashes.'),
        'exact_packages': exact_package_versions(),
        'images': images,
        'not_performed': [
            'No image tarball is exported by this asset set; image identity is the CI build ID.',
            'No deployment, household Home Assistant contact, phone operation or acoustic acceptance.',
        ],
        'assets': dict(sorted(assets.items())),
    }


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def sha256sums_text(digests):
    return ''.join(digest + '  ' + name + '\n' for name, digest in sorted(digests.items()))


def verify_sha256sums(directory, expected):
    """Require every expected asset, nothing else, and a matching digest."""
    sums = Path(directory) / SUMS
    listed = {}
    for line in sums.read_text(encoding='utf-8').splitlines():
        digest, separator, name = line.partition('  ')
        if not separator or not re.fullmatch(r'[0-9a-f]{64}', digest) or not name:
            raise ValueError('Malformed ' + SUMS + ' line: ' + line)
        if name in listed:
            raise ValueError(SUMS + ' repeats ' + name)
        listed[name] = digest
    if set(listed) != set(expected):
        raise ValueError(SUMS + ' does not describe exactly the release assets')
    for name, digest in sorted(listed.items()):
        if sha256_file(Path(directory) / name) != digest:
            raise ValueError('Digest mismatch for ' + name)
    return len(listed)


def assemble(*, run_id, tag, output, repository):
    """Download the run's evidence, rebuild the source archive and verify the bundle."""
    if not TAG_PATTERN.fullmatch(tag):
        raise ValueError('Use a new vMAJOR.MINOR.PATCH-beta.N tag')
    check_tag(tag)
    run = check_run(gh_json('api', 'repos/{}/actions/runs/{}'.format(repository, run_id)),
                    run_id=run_id)
    revision = run['head_sha']
    if output.exists():
        raise ValueError('The output directory must not exist: ' + str(output))
    output.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix='beta-evidence-') as staging:
        scans = download_evidence(run_id, repository, Path(staging))
        reports = {profile: json.loads(path.read_text(encoding='utf-8'))
                   for profile, path in scans.items()}
        bundle = archive_bytes(revision)
        (output / SOURCE_ASSET).write_bytes(bundle)
        files = verify_archive(bundle, revision)
        (output / SOURCE_METADATA).write_text(
            json.dumps({'source_commit': revision, 'run_id': str(run_id),
                        'platform': 'linux/amd64'}, sort_keys=True) + '\n',
            encoding='utf-8')
        for profile, path in scans.items():
            for name in EVIDENCE[profile][1:]:
                (output / name).write_bytes((path.parent / name).read_bytes())
    assets = {name: sha256_file(output / name)
              for name in sorted(p.name for p in output.iterdir() if p.is_file())}
    document = verification_document(revision=revision, tag=tag, run=run,
                                     reports=reports, assets=assets)
    (output / VERIFICATION).write_text(json.dumps(document, indent=1) + '\n',
                                       encoding='utf-8')
    expected = sorted([SOURCE_ASSET, SOURCE_METADATA, VERIFICATION]
                      + [name for _artifact, *members in EVIDENCE.values()
                         for name in members])
    digests = {name: sha256_file(output / name) for name in expected}
    (output / SUMS).write_text(sha256sums_text(digests), encoding='utf-8')
    verified = verify_sha256sums(output, expected)
    strays = sorted(p.name for p in output.iterdir()
                    if p.is_file() and p.name not in expected + [SUMS])
    if strays:
        raise ValueError('Unexpected files in the bundle: ' + ', '.join(strays))
    return {'tag': tag, 'source': revision, 'run': run_id, 'files': files,
            'assets': expected, 'sums_verified': verified}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', type=int, required=True,
                        help='Successful validate.yml push run on main')
    parser.add_argument('--tag', required=True, help='New vX.Y.Z-beta.N tag')
    parser.add_argument('--output', type=Path, required=True,
                        help='Release directory; it must not exist yet')
    parser.add_argument('--repo', default='4alvit/cisco-home-telephony')
    args = parser.parse_args(argv)
    try:
        result = assemble(run_id=args.run_id, tag=args.tag, output=args.output,
                          repository=args.repo)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, 'Cannot assemble the beta: {}\n'.format(error))
    print(json.dumps(result, indent=2))
    print('Next: create the tag, then upload the listed assets with gh release create '
          '--prerelease --notes-file.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
