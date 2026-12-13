"""Reject actionable image findings and incomplete package evidence."""
import copy
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('voice_security', ROOT / 'scripts/verify_voice_security.py')
security = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(security)


def report():
    return {'SchemaVersion': 2, 'ArtifactType': 'container_image',
            'Metadata': {'OS': {'Family': 'debian', 'Name': '13.7'}}, 'Results': [
        {'Class': 'os-pkgs', 'Type': 'debian', 'Packages': [
            {'Name': name, 'Version': version, 'Release': release,
             'Epoch': security.EXACT_EPOCHS.get(name, 0)}
            for name, (version, release) in security.EXACT_PACKAGES.items()]},
        {'Class': 'lang-pkgs', 'Type': 'python-pkg', 'Packages': [
            {'Name': 'aiohttp', 'Version': '3.14.0'},
            {'Name': 'Pillow', 'Version': '13.0.0'}]},
    ]}


class ImageSecurityTests(unittest.TestCase):
    def test_clean_complete_inventory_passes(self):
        self.assertTrue(security.verify(report())['passed'])

    def test_high_critical_language_findings_block_for_all_analyzers(self):
        for severity in ('HIGH', 'CRITICAL'):
            for analyzer in ('python-pkg', 'sbom'):
                for fixed in ('', '2.0'):
                    with self.subTest(severity=severity, analyzer=analyzer, fixed=fixed):
                        data = report()
                        data['Results'][1]['Packages'].append({'Name': 'example', 'Version': '1', 'AnalyzedBy': analyzer})
                        data['Results'][1]['Vulnerabilities'] = [
                            {'VulnerabilityID': 'CVE-example', 'PkgName': 'example', 'Severity': severity, 'FixedVersion': fixed}]
                        self.assertFalse(security.verify(data)['passed'])

    def test_fixed_os_findings_block_and_unfixed_remain_explicit(self):
        for severity in ('HIGH', 'CRITICAL'):
            for fixed in ('', '2.0'):
                with self.subTest(severity=severity, fixed=fixed):
                    data = report()
                    data['Results'][0]['Vulnerabilities'] = [
                        {'VulnerabilityID': 'CVE-example', 'PkgName': 'example', 'Severity': severity, 'FixedVersion': fixed}]
                    result = security.verify(data)
                    self.assertEqual(result['passed'], not bool(fixed))
                    self.assertEqual(result['all_severity_counts'], {severity: 1})
                    self.assertEqual(len(result['unfixed_os_high_critical']), int(not fixed))

    def test_installer_presence_blocks_even_without_vendor_sbom(self):
        data = report()
        data['Results'][1]['Packages'].append({'Name': 'pip', 'Version': '25.0.1'})
        self.assertFalse(security.verify(data)['passed'])

    def test_all_exact_native_fixes_are_required(self):
        for index in range(len(security.EXACT_PACKAGES)):
            with self.subTest(index=index):
                data = report(); data['Results'][0]['Packages'][index]['Release'] = 'old'
                self.assertFalse(security.verify(data)['passed'])
                data = report(); data['Results'][0]['Packages'].pop(index)
                self.assertFalse(security.verify(data)['passed'])
                # Identical duplicate (same Version/Release/Epoch) should now pass -
                # Trivy may report the same package multiple times in multi-layer images
                data = report(); data['Results'][0]['Packages'].append(copy.deepcopy(data['Results'][0]['Packages'][index]))
                self.assertTrue(security.verify(data)['passed'])
                # Duplicate with DIFFERENT version should fail
                data = report()
                dup = copy.deepcopy(data['Results'][0]['Packages'][index])
                dup['Version'] = '0.0.0'
                data['Results'][0]['Packages'].append(dup)
                self.assertFalse(security.verify(data)['passed'])

    def test_asterisk_profile_requires_native_and_python_inventory(self):
        data = report()
        data['Results'].pop()
        with self.assertRaises(ValueError):
            security.verify(data, profile='asterisk')
        with self.assertRaises(ValueError):
            security.verify(data)
        data = report()
        data['Results'][1]['Vulnerabilities'] = [
            {'VulnerabilityID': 'CVE-example', 'PkgName': 'example', 'Severity': 'HIGH'}]
        self.assertFalse(security.verify(data, profile='asterisk')['passed'])

    def test_asterisk_requires_one_reviewed_upstream_pillow(self):
        self.assertTrue(security.verify(report(), profile='asterisk')['passed'])
        for mutation in ('missing', 'outdated', 'debian'):
            with self.subTest(mutation=mutation):
                data = report()
                packages = data['Results'][1]['Packages']
                pillow = next(p for p in packages if p['Name'] == 'Pillow')
                if mutation == 'missing': packages.remove(pillow)
                if mutation == 'outdated': pillow['Version'] = '11.1.0'
                if mutation == 'debian':
                    data['Results'][0]['Packages'].append({'Name': 'python3-pil', 'Version': '11.1.0',
                                                            'Release': '5+deb13u4', 'SrcName': 'pillow'})
                self.assertFalse(security.verify(data, profile='asterisk')['passed'])
        # Identical duplicate Pillow should now pass - Trivy may report same package multiple times
        with self.subTest(mutation='duplicate'):
            data = report()
            packages = data['Results'][1]['Packages']
            packages.append(copy.deepcopy(next(p for p in packages if p['Name'] == 'Pillow')))
            self.assertTrue(security.verify(data, profile='asterisk')['passed'])
        # Duplicate with DIFFERENT version should fail
        with self.subTest(mutation='duplicate_different_version'):
            data = report()
            packages = data['Results'][1]['Packages']
            dup = copy.deepcopy(next(p for p in packages if p['Name'] == 'Pillow'))
            dup['Version'] = '11.1.0'
            packages.append(dup)
            self.assertFalse(security.verify(data, profile='asterisk')['passed'])

    def test_epoch_is_part_of_each_reviewed_native_package_identity(self):
        for name in ('ffmpeg', 'zlib1g'):
            with self.subTest(name=name):
                data = report()
                package = next(p for p in data['Results'][0]['Packages'] if p['Name'] == name)
                package.pop('Epoch')
                self.assertFalse(security.verify(data)['passed'])

    def test_pre_dsa_6613_zlib_is_rejected_in_both_runtime_profiles(self):
        for profile in ('voice', 'asterisk'):
            with self.subTest(profile=profile):
                data = report()
                package = next(p for p in data['Results'][0]['Packages'] if p['Name'] == 'zlib1g')
                package['Release'] = '1'
                self.assertFalse(security.verify(data, profile=profile)['passed'])

    def test_old_mbedtls_is_rejected_even_if_scanner_reports_no_advisory(self):
        data = report()
        data['Results'][0]['Packages'].append({'Name': 'libmbedcrypto7', 'Version': '2.28.3',
                                                'Release': '1', 'SrcName': 'mbedtls'})
        result = security.verify(data)
        self.assertFalse(result['passed'])
        self.assertTrue(any('EOL Mbed TLS' in finding for finding in result['blocking_findings']))

    def test_unreviewed_distribution_or_eol_metadata_is_rejected(self):
        for value in (None, {}, {'Family': 'debian', 'Name': '12.15'},
                      {'Family': 'debian', 'Name': '13.7', 'EOSL': True},
                      {'Family': 'alpine', 'Name': '13.7'}, {'Family': 'debian', 'Name': '13-unknown'}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                data = report()
                data['Metadata']['OS'] = value
                security.verify(data)

    def test_malformed_package_names_and_versions_fail_cleanly(self):
        for key in ('Name', 'Version'):
            for value in (1, {}, [], True, None, ''):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    data = report()
                    data['Results'][0]['Packages'][0][key] = value
                    security.verify(data)

    def test_incomplete_evidence_fails_closed(self):
        mutations = [lambda x: x.pop('Results'), lambda x: x.update(Results=[]),
                     lambda x: x['Results'].pop(), lambda x: x['Results'][1].pop('Packages'),
                     lambda x: x['Results'][1].update(Vulnerabilities=None),
                     lambda x: x['Results'][1].update(Vulnerabilities=[{'Severity': 'HIGH'}])]
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                data = report(); mutation(data)
                with self.assertRaises(ValueError): security.verify(data)
