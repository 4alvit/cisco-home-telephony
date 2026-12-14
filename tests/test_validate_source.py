"""The local source check must be the check CI runs, and no quieter.

`scripts/validate-source.py` is what the project's setup command runs, so it is
the only thing standing between "I ran the checks" and an untrue claim. It is
easy to leave it behind: add a compiled directory to the validate job and the
local run keeps passing without it.
"""
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github' / 'workflows' / 'validate.yml'
SPEC = importlib.util.spec_from_file_location(
    'validate_source', ROOT / 'scripts' / 'validate-source.py')
validate_source = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(validate_source)


def job_section(text, job):
    """Return one job's body from a workflow."""
    lines = text.splitlines()
    start = lines.index(f'  {job}:')
    body = []
    for line in lines[start + 1:]:
        if line.strip() and not line.startswith('   ') and line[:1] not in (' ',):
            break
        if line.startswith('  ') and not line.startswith('   ') and line.strip():
            break
        body.append(line)
    return '\n'.join(body)


class ValidateSourceTests(unittest.TestCase):
    def setUp(self):
        self.workflow = WORKFLOW.read_text()
        self.job = job_section(self.workflow, 'validate')
        self.script = (ROOT / 'scripts' / 'validate-source.py').read_text()

    def test_the_short_job_still_exists(self):
        self.assertIn('  validate:', self.workflow)
        self.assertIn('scripts/verify_docs_links.py', self.job)

    def test_the_local_check_runs_the_link_check_the_job_runs(self):
        self.assertIn('scripts/verify_docs_links.py', self.job)
        names = [name for name, _, _ in validate_source.checks()]
        self.assertEqual(names[0], 'documentation links')
        self.assertIn('verify_docs_links.py',
                      ' '.join(str(part) for part in
                               validate_source.checks()[0][1]))

    def test_the_local_check_discovers_the_tests_the_job_discovers(self):
        self.assertIn('-m unittest discover -s tests', self.job)
        self.assertIn('-m unittest discover -s tests',
                      ' '.join(str(part) for part in
                               validate_source.checks()[1][1]))

    def test_the_local_check_compiles_every_directory_the_job_compiles(self):
        self.assertIn('-m compileall -q ', self.job)
        start = self.job.index('-m compileall -q ')
        line = self.job[start:].splitlines()[0]
        targets = line.split('-q ', 1)[1].split()
        self.assertEqual(sorted(targets), sorted(validate_source.COMPILED))

    def test_the_local_check_syntax_checks_every_shell_script(self):
        self.assertIn('for script in scripts/*.sh; do bash -n "$script"; done',
                      self.job)
        self.assertEqual(validate_source.SHELL_CHECK,
                         'for script in scripts/*.sh; do bash -n "$script"; done')
        self.assertNotIn('shell=True', self.script)

    def test_a_failure_stops_the_run_before_later_checks(self):
        self.assertIn('if not step(name, command, shell)',
                      self.script)
        self.assertIn('return 1', self.script)

    def test_a_missing_test_dependency_is_named_rather_than_silent(self):
        self.assertIn('TEST_DEPENDENCIES', self.script)
        self.assertIn('find_spec', self.script)

    def test_the_checks_are_ordered_like_the_job(self):
        names = [name for name, _, _ in validate_source.checks()]
        self.assertEqual(names, ['documentation links', 'unit tests',
                                 'byte compilation', 'shell syntax'])


if __name__ == '__main__':
    unittest.main()
