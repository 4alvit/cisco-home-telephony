"""The cadence's own pull request must reach a person, not the approval bot.

`auto-approve` approves any same-repository pull request from a trusted author
that is not a draft, and `auto-merge` then lands it once the named checks pass.
A reviewed Debian snapshot date is a security decision, so both callers exclude
the cadence branch by name: a draft flag can be flipped and a label can be
removed, while a head branch written into the condition cannot.

These tests parse the three workflow files, so a rename on either side fails
here instead of silently re-enabling a self-merge.
"""
import re
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github' / 'workflows'
APPROVE = WORKFLOWS / 'auto-approve.yml'
MERGE = WORKFLOWS / 'auto-merge.yml'
CADENCE = WORKFLOWS / 'debian-snapshot-cadence.yml'


def job_body(text, job):
    """Return one job's body from a workflow."""
    lines = text.splitlines()
    body = []
    for line in lines[lines.index(f'  {job}:') + 1:]:
        if line.strip() and not line.startswith('   '):
            break
        body.append(line)
    return '\n'.join(body)


def condition(text, job):
    """Return a job's `if:` condition without its comment lines."""
    body = job_body(text, job)
    start = body.index('    if:')
    collected = []
    for line in body[start:].splitlines()[1:]:
        if line.strip() and not line.startswith('      '):
            break
        collected.append(line)
    return '\n'.join(line for line in collected
                     if not line.strip().startswith('#'))


def cadence_branch():
    """Read the branch the cadence pushes from the workflow that pushes it."""
    match = re.search(r'^\s*branch=(ci/\S+)$', CADENCE.read_text(),
                      re.MULTILINE)
    if not match:
        raise AssertionError('the cadence workflow no longer names its branch')
    return match.group(1)


def exclusion(branch):
    return f"!startsWith(github.event.pull_request.head.ref, '{branch}')"


class ApprovalExclusionTests(unittest.TestCase):
    def test_the_cadence_still_pushes_one_named_branch(self):
        self.assertEqual(cadence_branch(), 'ci/debian-snapshot-bump')

    def test_the_approval_bot_never_approves_that_branch(self):
        self.assertIn(exclusion(cadence_branch()),
                      condition(APPROVE.read_text(), 'auto-approve'))

    def test_the_merge_bot_excludes_that_branch_on_the_event_carrying_it(self):
        self.assertIn(exclusion(cadence_branch()),
                      condition(MERGE.read_text(), 'auto-merge'))

    def test_the_exclusion_is_a_condition_and_not_a_comment(self):
        function = exclusion(cadence_branch())
        for path in (APPROVE, MERGE):
            with self.subTest(workflow=path.name):
                text = path.read_text()
                self.assertIn(function, text)
                self.assertIn(function, condition(
                    text, 'auto-approve' if path == APPROVE else 'auto-merge'))

    def test_both_callers_are_still_trusted_author_gated(self):
        # The exclusion is an additional gate, never a replacement for the
        # trusted-author check that was already there.
        for path in (APPROVE, MERGE):
            with self.subTest(workflow=path.name):
                self.assertIn('"californiantiramisu"', path.read_text())


if __name__ == '__main__':
    unittest.main()
