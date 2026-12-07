"""Exercise the beta assembly rules without GitHub, Docker or image builds.

The fixtures are built from the gate's own reviewed package table, so a new or
moved Debian pin cannot silently pass the packager while failing the image gate.
"""

import gzip
import importlib.util
import io
import json
import subprocess
import tarfile
import tempfile
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'package-beta-release.py'
SPEC = importlib.util.spec_from_file_location('package_beta_release', SCRIPT)
BETA = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BETA)
GATE = BETA.security_gate()


def committed_packages():
    return [{'Name': name, 'Version': version, 'Release': release,
             'Epoch': GATE.EXACT_EPOCHS.get(name, 0), 'SrcName': name}
            for name, (version, release) in GATE.EXACT_PACKAGES.items()]


def scan_report(profile, *, findings=(), packages=None, image_id='sha256:' + 'a' * 64):
    language = [{'Name': 'websockets', 'Version': '17.4'}]
    if profile == 'asterisk':
        language.append({'Name': 'Pillow', 'Version': '13.0.0'})
    return {
        'SchemaVersion': 2,
        'ArtifactType': 'container_image',
        'Metadata': {'OS': {'Family': 'debian', 'Name': '13.8'},
                     'ImageID': image_id,
                     'RepoTags': ['cisco-home-ci/' + profile + ':pilot'],
                     'Size': 100},
        'Results': [
            {'Class': 'os-pkgs', 'Type': 'debian',
             'Packages': committed_packages() if packages is None else packages,
             'Vulnerabilities': list(findings)},
            {'Class': 'lang-pkgs', 'Type': 'python-pkg', 'Packages': language,
             'Vulnerabilities': []},
        ],
    }


RUN = {'id': 7, 'status': 'completed', 'conclusion': 'success',
       'path': '.github/workflows/validate.yml', 'event': 'push',
       'head_branch': 'main', 'head_sha': 'b' * 40, 'run_attempt': 1}


class RunMetadataTests(unittest.TestCase):
    def test_successful_main_push_is_accepted(self):
        recorded = BETA.check_run(dict(RUN), run_id=7)
        self.assertEqual(recorded['head_sha'], 'b' * 40)
        self.assertEqual(recorded['workflow'], '.github/workflows/validate.yml')
        self.assertEqual(recorded['run_attempt'], 1)

    def test_anything_but_a_successful_main_push_is_rejected(self):
        rejected = [
            {'conclusion': 'failure'},
            {'conclusion': None, 'status': 'in_progress'},
            {'event': 'pull_request'},
            {'head_branch': 'feature'},
            {'path': '.github/workflows/voice-wake.yml'},
            {'head_sha': 'b' * 7},
            {'run_attempt': 0},
        ]
        for override in rejected:
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    BETA.check_run({**RUN, **override}, run_id=7)
        with self.assertRaises(ValueError):
            BETA.check_run(dict(RUN), run_id=8)

    def test_only_new_beta_tags_are_allowed(self):
        for tag in ('v0.1.0-beta.35', 'v1.2.3-beta.1'):
            self.assertTrue(BETA.TAG_PATTERN.fullmatch(tag), tag)
        for tag in ('v0.1.0', 'v0.1.0-rc.1', 'v0.1.0-beta.0', 'beta.35', 'v0.1-beta.1'):
            self.assertIsNone(BETA.TAG_PATTERN.fullmatch(tag), tag)


class VerificationDocumentTests(unittest.TestCase):
    def test_pins_and_scan_counts_come_from_the_downloaded_reports(self):
        findings = [{'VulnerabilityID': 'CVE-2026-9001', 'PkgName': 'libc6',
                     'Severity': 'HIGH'}]
        document = BETA.verification_document(
            revision='b' * 40, tag='v0.1.0-beta.35',
            run=BETA.check_run(dict(RUN), run_id=7),
            reports={'voice': scan_report('voice', findings=findings),
                     'asterisk': scan_report('asterisk', findings=findings)},
            assets={'source.json': 'c' * 64})
        self.assertEqual(document['schema'], 1)
        self.assertEqual(document['source'], 'b' * 40)
        self.assertEqual(document['tag'], 'v0.1.0-beta.35')
        self.assertEqual(document['run']['id'], 7)
        self.assertEqual(document['exact_packages']['libzstd1'], '1.5.7+dfsg-1+deb13u1')
        self.assertEqual(document['exact_packages']['zlib1g'],
                         '1:1.3.dfsg+really1.3.1-1+deb13u1')
        self.assertEqual(document['exact_packages']['ffmpeg'], '7:7.1.6-0+deb13u1')
        self.assertEqual(set(document['images']), {'voice', 'asterisk'})
        for profile in ('voice', 'asterisk'):
            image = document['images'][profile]
            self.assertEqual(image['image_id'], 'sha256:' + 'a' * 64)
            self.assertEqual(image['operating_system'], '13.8')
            self.assertEqual(image['findings'], {'HIGH': 1})
            self.assertEqual(image['unfixed_os_high_critical'], 1)
            self.assertIn('blocking findings none', image['security_gate'])
            self.assertNotIn('blocking_findings', image)
        self.assertEqual(document['assets'], {'source.json': 'c' * 64})

    def test_a_fixed_high_finding_blocks_the_bundle(self):
        fixed = [{'VulnerabilityID': 'CVE-2026-9002', 'PkgName': 'openssl',
                  'Severity': 'HIGH', 'FixedVersion': '3.5.11-1~deb13u1'}]
        with self.assertRaises(ValueError):
            BETA.verification_document(
                revision='b' * 40, tag='v0.1.0-beta.35',
                run=BETA.check_run(dict(RUN), run_id=7),
                reports={'voice': scan_report('voice', findings=fixed)},
                assets={})

    def test_a_report_without_the_reviewed_pin_blocks_the_bundle(self):
        packages = [package for package in committed_packages()
                    if package['Name'] != 'libzstd1']
        with self.assertRaises(ValueError):
            BETA.verification_document(
                revision='b' * 40, tag='v0.1.0-beta.35',
                run=BETA.check_run(dict(RUN), run_id=7),
                reports={'voice': scan_report('voice', packages=packages)},
                assets={})


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.original_root = BETA.ROOT
        self.directory = tempfile.TemporaryDirectory()
        repository = Path(self.directory.name)
        BETA.ROOT = repository
        self.revision = self.commit(repository)

    def tearDown(self):
        BETA.ROOT = self.original_root
        self.directory.cleanup()

    def commit(self, repository):
        def run(*arguments):
            return subprocess.run(['git', '-C', str(repository), *arguments],
                                  check=True, capture_output=True).stdout
        run('init', '-q')
        run('config', 'user.email', 'tests@example.invalid')
        run('config', 'user.name', 'Tests')
        (repository / 'README.md').write_text('source\n')
        (repository / 'docs').mkdir()
        (repository / 'docs' / 'note.txt').write_text('nested\n')
        (repository / 'run.sh').write_text('#!/bin/sh\n')
        (repository / 'run.sh').chmod(0o755)
        run('add', '.')
        run('commit', '-q', '-m', 'fixture')
        return run('rev-parse', 'HEAD').decode().strip()

    def test_archive_matches_every_committed_blob_and_mode(self):
        first = BETA.archive_bytes(self.revision)
        self.assertEqual(first, BETA.archive_bytes(self.revision))
        self.assertEqual(BETA.verify_archive(first, self.revision), 3)
        with tarfile.open(fileobj=io.BytesIO(first), mode='r:gz') as archive:
            modes = {member.name.split('/', 1)[1]: member.mode
                     for member in archive.getmembers() if member.isfile()}
        self.assertEqual(modes['run.sh'] & 0o777, 0o755)
        self.assertEqual(modes['README.md'] & 0o777, 0o644)

    def test_tampered_archive_is_rejected(self):
        payload = BETA.archive_bytes(self.revision)
        with tarfile.open(fileobj=io.BytesIO(payload), mode='r:gz') as archive:
            members = [(member, archive.extractfile(member).read())
                       for member in archive.getmembers() if member.isfile()]
        tampered = io.BytesIO()
        with gzip.GzipFile(fileobj=tampered, mode='wb', mtime=0, filename='') as output:
            with tarfile.open(fileobj=output, mode='w') as archive:
                for member, data in members:
                    if member.name.endswith('README.md'):
                        data = b'edited\n'
                    member.size = len(data)
                    archive.addfile(member, io.BytesIO(data))
        with self.assertRaises(ValueError):
            BETA.verify_archive(tampered.getvalue(), self.revision)


class ChecksumTests(unittest.TestCase):
    def test_sums_verify_and_reject_edits_or_strays(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'a.json').write_text('{"a": 1}\n')
            (root / 'b.tar.gz').write_bytes(b'bundle')
            digests = {name: BETA.sha256_file(root / name)
                       for name in ('a.json', 'b.tar.gz')}
            (root / 'SHA256SUMS').write_text(BETA.sha256sums_text(digests))
            self.assertEqual(BETA.verify_sha256sums(root, sorted(digests)), 2)

            (root / 'b.tar.gz').write_bytes(b'edited')
            with self.assertRaises(ValueError):
                BETA.verify_sha256sums(root, sorted(digests))

            (root / 'b.tar.gz').write_bytes(b'bundle')
            with self.assertRaises(ValueError):
                BETA.verify_sha256sums(root, ['a.json'])


class WorkflowContractTests(unittest.TestCase):
    def test_preserved_artifact_names_match_the_workflow(self):
        workflow = (ROOT / '.github' / 'workflows' / 'validate.yml').read_text()
        for profile, (artifact, *members) in BETA.EVIDENCE.items():
            with self.subTest(profile=profile):
                self.assertIn('name: ' + artifact, workflow)
                for member in members:
                    self.assertIn(member, workflow)


if __name__ == '__main__':
    unittest.main()
