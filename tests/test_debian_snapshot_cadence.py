"""Exercise the snapshot cadence without the network, Docker or any image build.

The cadence's failure mode is silence: a scheduled run that quietly concludes
"nothing to do" while the gate is about to redden leaves the repository without
a control. These tests pin the measurement itself — what counts as a moved
binary, what counts as installed, which date is chosen, and what the run refuses
to do.
"""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    'debian_snapshot_cadence', ROOT / 'scripts' / 'debian_snapshot_cadence.py')
cadence = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cadence)

PIN = '20260101T000000Z'
LATER = '20260108T000000Z'
ZLIB_PIN = '20251201T160000Z'


def index(*entries):
    """Build a Packages-index body from (package, version, source) triples."""
    stanzas = []
    for name, version, source in entries:
        lines = [f'Package: {name}', f'Version: {version}',
                 'Architecture: amd64', f'Filename: pool/main/{name}.deb']
        if source:
            lines.insert(2, f'Source: {source}')
        stanzas.append('\n'.join(lines))
    return '\n\n'.join(stanzas).encode() + b'\n'


def installed_output(base, plan):
    return f"""###BASE###
{chr(10).join(base)}
###PLAN###
{chr(10).join(plan)}
""".encode()


class FakeArchive:
    """Stand-ins for the snapshot service and the live security archive."""

    def __init__(self, pinned, live, dates=None, advisories=None):
        # A date without a fixture serves an index that carries none of the fix.
        self.unrelated = cadence.parse_index(index(
            ('base-files', '13.8', 'base-files')))
        self.indexes = {PIN: pinned, None: live}
        self.indexes.update(dates or {})
        self.advisories_by_package = advisories or {}
        self.fetched = []

    def index(self, timestamp, archive, suite):
        self.fetched.append((timestamp, archive, suite))
        return self.indexes.get(timestamp, self.unrelated)

    def evidence(self, timestamp, archive, suite):
        return {'url': f'https://example.invalid/{timestamp}/{suite}',
                'bytes': 328776, 'sha256': 'a' * 64}

    def advisories(self):
        return self.advisories_by_package


class DockerfileTests(unittest.TestCase):
    def test_both_images_still_declare_the_measured_suites(self):
        for _, dockerfile, _, _ in cadence.IMAGES:
            text = (ROOT / dockerfile).read_text()
            for suite in ('trixie main', 'trixie-updates main',
                          'trixie-security main'):
                self.assertIn(suite, text, dockerfile)
            self.assertIn('/archive/debian/', text)
            self.assertIn('/archive/debian-security/', text)

    def test_the_cadence_measures_the_base_tag_the_helper_resolves(self):
        for name, _, helper, base in cadence.IMAGES:
            with self.subTest(image=name):
                self.assertIn(base, (ROOT / helper).read_text())

    def test_declared_pins_are_read_from_the_final_stage_only(self):
        specs = cadence.parse_dockerfile_installs(
            (ROOT / 'containers/asterisk/Dockerfile').read_text())
        pins = dict(cadence.declared_pins(specs))
        self.assertIn('ffmpeg', pins)
        self.assertIn('libssl3t64', pins)
        self.assertIn('python3', specs)
        # The zlib repair reads its own snapshot and belongs to its own control.
        self.assertNotIn('zlib1g', pins)
        self.assertNotIn('build-essential', specs)

    def test_every_pin_a_dockerfile_states_is_read_for_both_images(self):
        for _, dockerfile, _, _ in cadence.IMAGES:
            specs = cadence.parse_dockerfile_installs((ROOT / dockerfile).read_text())
            self.assertIn('openssl=3.5.10-1~deb13u1', specs)
            self.assertIn('tzdata', specs)


class DocumentationTests(unittest.TestCase):
    def test_the_documentation_names_the_reviewed_date_once(self):
        """A historical note that repeats the current date would be rewritten."""
        pin = cadence.find_pin(ROOT)
        text = (ROOT / 'docs' / 'ci-images.md').read_text()
        self.assertEqual(text.count(pin), 1,
                         'the current reviewed date appears more than once, so '
                         'the next bump would rewrite a historical record')



class VersionTests(unittest.TestCase):
    def test_debian_version_order(self):
        cases = [('2.41-12+deb13u5', '2.41-12+deb13u6', -1),
                 ('1.26.2-1+deb13u3', '1.26.2-1+deb13u2', 1),
                 ('3.5.10-1~deb13u1', '3.5.10-1', -1),
                 ('7:7.1.6-0+deb13u1', '7:7.1.6-0+deb13u1', 0),
                 ('1:1.3.dfsg+really1.3.1-1+deb13u1', '1.3.0-1', 1),
                 ('2.9.0-1~deb13u1', '2.9.0-1+deb13u1', -1)]
        for left, right, expected in cases:
            with self.subTest(left=left, right=right):
                self.assertEqual(cadence.compare_versions(left, right), expected)
                self.assertEqual(cadence.compare_versions(right, left), -expected)

    def test_a_served_version_must_be_at_least_the_fix(self):
        entry = {'libc6': {'version': '2.41-12+deb13u6', 'source': 'glibc'}}
        self.assertTrue(cadence.serves(entry, 'libc6', '2.41-12+deb13u6'))
        self.assertTrue(cadence.serves(entry, 'libc6', '2.41-12+deb13u5'))
        self.assertFalse(cadence.serves(entry, 'libc6', '2.41-12+deb13u7'))
        self.assertFalse(cadence.serves(entry, 'libdbus-1-3', '1.16.6-0+deb13u1'))


class IndexTests(unittest.TestCase):
    def test_source_package_is_read_without_its_version(self):
        parsed = cadence.parse_index(index(
            ('libdbus-1-3', '1.16.6-0+deb13u1', 'dbus'),
            ('openssl', '3.5.10-1~deb13u1', 'openssl (3.5.10-1~deb13u1)')))
        self.assertEqual(parsed['libdbus-1-3']['source'], 'dbus')
        self.assertEqual(parsed['openssl']['source'], 'openssl')

    def test_an_index_without_stanzas_is_refused(self):
        with self.assertRaises(cadence.CadenceError):
            cadence.parse_index(b'\n\n')

    def test_only_binaries_that_moved_are_reported(self):
        pinned = cadence.parse_index(index(
            ('libc6', '2.41-12+deb13u5', 'glibc'),
            ('openssl', '3.5.10-1~deb13u1', 'openssl'),
            ('openvpn', '2.6.14-1+deb13u3', None)))
        live = cadence.parse_index(index(
            ('libc6', '2.41-12+deb13u6', 'glibc'),
            ('openssl', '3.5.10-1~deb13u1', 'openssl'),
            ('libjcodings-java', '1.0.58-1+deb13u1', 'jcodings')))
        moved = cadence.moved_binaries(pinned, live)
        self.assertEqual([entry['package'] for entry in moved],
                         ['libc6', 'libjcodings-java', 'openvpn'])
        by_name = {entry['package']: entry for entry in moved}
        self.assertEqual(by_name['libc6']['direction'], 'moved')
        self.assertEqual(by_name['libjcodings-java']['direction'], 'new')
        self.assertEqual(by_name['openvpn']['direction'], 'withdrawn')
        self.assertIsNone(by_name['libjcodings-java']['pinned_version'])


class AdvisoryTests(unittest.TestCase):
    LIST = ('[08 Dec 2026] DSA-6693-1 glibc - security update\n'
            '\t{CVE-2026-84243 CVE-2026-136270}\n'
            '\t[trixie] - glibc 2.41-12+deb13u6\n'
            '[08 Dec 2026] DSA-6692-1 dbus - security update\n'
            '\t{CVE-2026-143951}\n'
            '\t[trixie] - dbus 1.16.6-0+deb13u1\n'
            '\t[bullseye] - dbus 1.12.28-0+deb11u1\n')

    def test_advisories_are_named_by_source_and_trixie_version(self):
        advisories = cadence.parse_advisories(self.LIST)
        self.assertEqual(advisories[('glibc', '2.41-12+deb13u6')]['id'], 'DSA-6693-1')
        self.assertEqual(advisories[('dbus', '1.16.6-0+deb13u1')]['date'],
                         '08 Dec 2026')
        self.assertNotIn(('dbus', '1.12.28-0+deb11u1'), advisories)


class CandidateTests(unittest.TestCase):
    def test_candidates_are_midnights_after_the_pin_loss_last_hours(self):
        stamps = list(cadence.snapshot_timestamps(
            PIN, time.strptime('20260103T013000Z', '%Y%m%dT%H%M%SZ')))
        kinds = [kind for _, kind in stamps]
        midnights = [stamp for stamp, kind in stamps if kind == 'midnight']
        self.assertEqual(midnights, ['20260102T000000Z', '20260103T000000Z'])
        self.assertIn('hourly', kinds)
        self.assertTrue(all(stamp > PIN for stamp, _ in stamps))

    def test_the_earliest_date_that_serves_every_fix_wins(self):
        needed = [{'package': 'libc6', 'live_version': '2.41-12+deb13u6'},
                  {'package': 'libdbus-1-3', 'live_version': '1.16.6-0+deb13u1'}]
        dates = {
            '20260102T000000Z': cadence.parse_index(index(
                ('libc6', '2.41-12+deb13u6', 'glibc'))),
            '20260103T000000Z': cadence.parse_index(index(
                ('libc6', '2.41-12+deb13u6', 'glibc'),
                ('libdbus-1-3', '1.16.6-0+deb13u1', 'dbus'))),
        }
        archive = FakeArchive({}, {}, dates)
        candidates = [('20260102T000000Z', 'midnight'),
                      ('20260103T000000Z', 'midnight')]
        chosen, kind, tried = cadence.earliest_serving(candidates, needed, archive)
        self.assertEqual((chosen, kind), ('20260103T000000Z', 'midnight'))
        self.assertEqual(tried, ['20260102T000000Z', '20260103T000000Z'])

    def test_a_fix_no_date_serves_yet_is_not_a_bump(self):
        archive = FakeArchive(cadence.parse_index(index(
            ('libc6', '2.41-12+deb13u5', 'glibc'))),
            cadence.parse_index(index(('libc6', '2.41-12+deb13u6', 'glibc'))))
        needed = [{'package': 'libc6', 'live_version': '2.41-12+deb13u6'}]
        chosen, _, tried = cadence.earliest_serving([], needed, archive)
        self.assertIsNone(chosen)
        self.assertEqual(tried, [])


class InstalledSetTests(unittest.TestCase):
    def test_incomplete_index_fetch_is_refused(self):
        runner = lambda command, script: type(
            'Result', (), {'stdout': b'###INCOMPLETE###\n###BASE###\n###PLAN###\n'})()
        with self.assertRaises(cadence.CadenceError):
            cadence.installed_packages('debian:trixie-slim', ['tzdata'], PIN, runner)

    def test_base_and_plan_are_merged(self):
        runner = lambda command, script: type('Result', (), {
            'stdout': installed_output(['bash', 'libc6'],
                                       ['Inst libdbus-1-3 (1.16.6-0+deb13u1 ...)',
                                        'Conf libdbus-1-3 (1.16.6-0+deb13u1 ...)',
                                        'WARNING: apt does not have a stable CLI'])})()
        names = cadence.installed_packages('debian:trixie-slim', ['tzdata'],
                                          PIN, runner)
        self.assertEqual(names, {'bash', 'libc6', 'libdbus-1-3'})

    def test_the_resolution_reads_the_pinned_archive_over_plain_http(self):
        commands = {}

        def runner(command, script):
            commands.update(script=script, command=command)
            return type('Result', (), {
                'stdout': installed_output(['bash'], [])})()

        cadence.installed_packages('debian:trixie-slim', ['tzdata'], PIN, runner)
        self.assertIn(f'{cadence.SNAPSHOT_PLAIN}/debian/{PIN}', commands['script'])
        self.assertIn(f'{cadence.SNAPSHOT_PLAIN}/debian-security/{PIN}',
                      commands['script'])
        self.assertIn('--platform', commands['command'])
        self.assertIn('no-install-recommends', commands['script'])


class RepositoryTests(unittest.TestCase):
    def repository(self, files):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        subprocess.run(['git', 'init', '-q', str(root)], check=True)
        subprocess.run(['git', '-C', str(root), 'add', '-A'], check=True)
        return root

    def pin_files(self, pin):
        files = {}
        for name in cadence.PINNED_FILES:
            if name.endswith('Dockerfile'):
                files[name] = (f'LABEL {cadence.PIN_LABEL}="{pin}"\n'
                               f'# debian-security/{ZLIB_PIN}\n')
            else:
                files[name] = f'pin {pin}, zlib {ZLIB_PIN}\n'
        return files

    def test_the_pin_is_read_from_the_image_labels(self):
        root = self.repository(self.pin_files(PIN))
        self.assertEqual(cadence.find_pin(root), PIN)

    def test_labels_that_disagree_refuse_instead_of_guessing(self):
        files = self.pin_files(PIN)
        files['containers/asterisk/Dockerfile'] = (
            f'LABEL {cadence.PIN_LABEL}="{LATER}"\n')
        root = self.repository(files)
        with self.assertRaises(cadence.CadenceError):
            cadence.find_pin(root)

    def test_the_date_moves_in_every_file_and_only_there(self):
        root = self.repository(self.pin_files(PIN))
        changed = cadence.rewrite_pin(root, PIN, LATER)
        self.assertEqual(sorted(changed), sorted(cadence.PINNED_FILES))
        for name in cadence.PINNED_FILES:
            text = (root / name).read_text()
            self.assertIn(LATER, text)
            self.assertNotIn(PIN, text)
            self.assertIn(ZLIB_PIN, text)

    def test_a_missing_place_refuses_to_move_the_date(self):
        files = self.pin_files(PIN)
        del files['docs/ci-images.md']
        root = self.repository(files)
        with self.assertRaises(cadence.CadenceError):
            cadence.rewrite_pin(root, PIN, LATER)


class ReportFileTests(unittest.TestCase):
    def test_reports_land_in_a_fixed_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            report = {'pin': PIN, 'warranted': True, 'candidate': LATER,
                      'summary': 'Debian snapshot line', 'moved': [],
                      'pr_body': 'body\n'}
            directory = cadence.write_reports(report, root)
            self.assertEqual(directory, root / '.build' / 'snapshot-cadence')
            self.assertEqual((directory / 'pr-body.md').read_text(), 'body\n')
            self.assertIn('Debian snapshot line',
                          (directory / 'job-summary.md').read_text())
            self.assertEqual(json.loads(
                (directory / 'report.json').read_text())['pin'], PIN)
            cadence.write_reports({**report, 'pr_body': None}, root)
            self.assertFalse((directory / 'pr-body.md').exists())



class ReportTests(unittest.TestCase):
    PINNED = index(('libc6', '2.41-12+deb13u5', 'glibc'),
                   ('libdbus-1-3', '1.16.6-0+deb13u1', 'dbus'),
                   ('openvpn', '2.6.14-1+deb13u3', None),
                   ('openssl', '3.5.10-1~deb13u1', 'openssl'),
                   ('ffmpeg', '7:7.1.6-0+deb13u1', 'ffmpeg'))
    LIVE = index(('libc6', '2.41-12+deb13u6', 'glibc'),
                 ('libdbus-1-3', '1.16.6-0+deb13u1', 'dbus'),
                 ('openvpn', '2.6.14-1+deb13u4', None),
                 ('openssl', '3.5.10-1~deb13u1', 'openssl'),
                 ('ffmpeg', '7:7.1.6-0+deb13u1', 'ffmpeg'))

    def runner(self, names):
        return lambda command, script: type('Result', (), {
            'stdout': installed_output(names, [])})()

    def candidate_index(self, extra=()):
        """An index for the date that carries every pin the Dockerfiles state."""
        entries = []
        for _, dockerfile, _, _ in cadence.IMAGES:
            entries.extend((name, version, None) for name, version in
                           cadence.declared_pins(
                               cadence.parse_dockerfile_installs(
                                   (ROOT / dockerfile).read_text())))
        return cadence.parse_index(index(*(entries + list(extra))))

    def test_moved_binaries_the_images_do_not_install_are_a_clean_no_op(self):
        archive = FakeArchive(cadence.parse_index(self.PINNED),
                              cadence.parse_index(self.LIVE))
        report = cadence.build_report(ROOT, pin=PIN, archive=archive,
                                      runner=self.runner(['bash', 'openssl']))
        self.assertFalse(report['warranted'])
        self.assertEqual(report['files'], [])
        self.assertIn('no bump needed', report['summary'])
        self.assertEqual(len(report['summary'].splitlines()), 1)
        self.assertIn('glibc', report['summary'])
        self.assertIn('2.41-12+deb13u5->2.41-12+deb13u6', report['summary'])

    def test_an_installed_binary_that_moved_is_a_bump(self):
        dates = {LATER: self.candidate_index(
            [('libc6', '2.41-12+deb13u6', 'glibc')])}
        archive = FakeArchive(cadence.parse_index(self.PINNED),
                              cadence.parse_index(self.LIVE), dates,
                              {('glibc', '2.41-12+deb13u6'):
                               {'id': 'DSA-6693-1', 'date': '08 Dec 2026'}})
        report = cadence.build_report(
            ROOT, pin=PIN, archive=archive,
            now=time.strptime('20260109T000000Z', '%Y%m%dT%H%M%SZ'),
            runner=self.runner(['bash', 'libc6', 'openssl', 'ffmpeg']))
        self.assertTrue(report['warranted'])
        self.assertEqual(report['candidate'], LATER)
        self.assertEqual([entry['package'] for entry in report['needed']],
                         ['libc6'])
        self.assertIn('DSA-6693-1', json.dumps(report['needed']))
        self.assertIn('DSA-6693-1', report['pr_body'])
        self.assertIn('Draft on purpose', report['pr_body'])
        self.assertIn('Nothing was built or scanned', report['pr_body'])
        self.assertIn(LATER, report['summary'])

    def test_a_pin_that_no_date_serves_blocks_the_bump(self):
        dates = {LATER: self.candidate_index(
            [('libc6', '2.41-12+deb13u6', 'glibc'),
             ('openssl', '3.5.10-1~deb13u2', 'openssl')])}
        archive = FakeArchive(cadence.parse_index(self.PINNED),
                              cadence.parse_index(self.LIVE), dates)
        with self.assertRaises(cadence.CadenceError) as raised:
            cadence.build_report(
                ROOT, pin=PIN, archive=archive,
                now=time.strptime('20260109T000000Z', '%Y%m%dT%H%M%SZ'),
                runner=self.runner(['libc6', 'openssl', 'ffmpeg']))
        self.assertIn('openssl', str(raised.exception))

    def test_the_written_report_carries_what_the_workflow_needs(self):
        dates = {LATER: self.candidate_index(
            [('libc6', '2.41-12+deb13u6', 'glibc')])}
        archive = FakeArchive(cadence.parse_index(self.PINNED),
                              cadence.parse_index(self.LIVE), dates)
        report = cadence.build_report(
            ROOT, pin=PIN, archive=archive,
            now=time.strptime('20260109T000000Z', '%Y%m%dT%H%M%SZ'),
            runner=self.runner(['libc6', 'openssl', 'ffmpeg']))
        serialised = json.loads(json.dumps({key: value for key, value
                                            in report.items()
                                            if key != 'pr_body'}))
        self.assertTrue(serialised['warranted'])
        self.assertEqual(serialised['evidence']['candidate']['sha256'], 'a' * 64)
        self.assertEqual(serialised['pin'], PIN)


if __name__ == '__main__':
    unittest.main()
