#!/usr/bin/env python3
"""Run the source checks the `validate` job runs, from a working tree.

The project's setup command runs this file, so it has to be the same check CI
makes and no quieter: the documentation link check, the full test discovery, the
byte compilation of every shipped source directory, and the shell syntax check.
`tests/test_validate_source.py` fails if this file and the job ever disagree.

It does not install dependencies, build an image or run the scanner. It also
does not take the documentation-only shortcut: a local run always runs
everything, in the order the job runs it, and stops at the first failure.
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Keep this tuple identical to the `compileall` arguments in the validate job.
COMPILED = ('scripts',
            'voice_assistant',
            'containers/asterisk',
            'tools/firmware_lab',
            'tools/sip_video',
            'tools/l16_lab')

# Keep this identical to the loop in the validate job.
SHELL_CHECK = 'for script in scripts/*.sh; do bash -n "$script"; done'

# What the validate job installs before the tests; named here only to explain a
# failure precisely instead of leaving 24 import errors to be read as defects.
TEST_DEPENDENCIES = ('numpy', 'PIL', 'yaml', 'jinja2', 'aiohttp', 'websockets')


def step(name, command, shell=False):
    """Run one check from the repository root and report its verdict."""
    shown = command if shell else ' '.join(str(part) for part in command)
    print(f'== {name}: {shown}', flush=True)
    result = subprocess.run(command, cwd=ROOT, shell=shell)
    if result.returncode:
        print(f'== {name}: FAILED (exit {result.returncode})', file=sys.stderr,
              flush=True)
        return False
    print(f'== {name}: passed', flush=True)
    return True


def missing_dependencies():
    """Report the test dependencies this interpreter cannot import."""
    import importlib.util

    missing = []
    for name in TEST_DEPENDENCIES:
        try:
            if importlib.util.find_spec(name) is None:
                missing.append(name)
        except (ImportError, ValueError):
            missing.append(name)
    return missing


def explain_dependencies():
    """Say plainly when the failure ahead is a missing dependency, not source."""
    missing = missing_dependencies()
    if not missing:
        return
    print('== test dependencies: missing ' + ', '.join(missing), file=sys.stderr,
          flush=True)
    print('==   install numpy, Pillow, PyYAML, Jinja2 and '
          'voice_assistant/requirements-websocket.txt into the environment that '
          'runs this check; the import errors below are that gap, not a source '
          'defect.', file=sys.stderr, flush=True)


def checks():
    """The checks, in the order the validate job runs them."""
    return [
        ('documentation links',
         [sys.executable, 'scripts/verify_docs_links.py'], False),
        ('unit tests',
         [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-v'],
         False),
        ('byte compilation',
         [sys.executable, '-m', 'compileall', '-q', *COMPILED], False),
        ('shell syntax', ['bash', '-c', SHELL_CHECK], False),
    ]


def main():
    if not (ROOT / 'scripts' / 'verify_docs_links.py').is_file():
        print('Not a cisco-home-telephony working tree: ' + str(ROOT),
              file=sys.stderr)
        return 2
    explain_dependencies()
    for name, command, shell in checks():
        if not step(name, command, shell):
            print('Source validation stopped at the first failure.', file=sys.stderr)
            return 1
    print('Source validation passed: links, tests, byte compilation, shell syntax.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
