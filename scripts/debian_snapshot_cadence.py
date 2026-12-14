#!/usr/bin/env python3
"""Measure the Debian security archive and move the reviewed snapshot date.

The image scan gate blocks on distributor-fixed HIGH/CRITICAL findings. When a
DSA for an installed package is published, the reviewed snapshot date cannot
serve the fix, so the gate reddens every pull request until the date moves. This
script performs that measurement without reading advisory titles: it diffs the
``trixie-security`` binary-amd64 index at the pinned snapshot date against the
live archive, keeps the binaries the images actually install, and reports
whether the pinned date lacks a fixed version that a snapshot date can serve.

It never builds an image and never runs the scanner. The pull request it writes
is verified by that pull request's own CI, which rebuilds every image and runs
the gate again.

Exit status 0 means the measurement completed (a bump may or may not be
warranted); exit status 1 means the measurement could not reach a conclusion.
"""

from __future__ import annotations

import argparse
import calendar
import hashlib
import json
import lzma
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

SNAPSHOT_ROOT = 'https://snapshot.debian.org/archive'
# The slim base images carry no CA bundle, and the Dockerfiles bootstrap
# themselves over plain HTTP for exactly that reason. Only package *indexes* are
# read here, over a read-only public archive, and APT still verifies the Debian
# Release signature and every package hash; the alternative would be a TLS
# connection nobody can verify or a CA bundle plumbed into the container.
SNAPSHOT_PLAIN = 'http://snapshot.debian.org/archive'  # NOSONAR
LIVE_SECURITY_ROOT = 'https://deb.debian.org/debian-security'
DSA_LIST_URL = ('https://salsa.debian.org/security-tracker-team/'
                'security-tracker/-/raw/master/data/DSA/list')
PIN_LABEL = 'io.cisco-home-telephony.debian.snapshot'
TIMESTAMP = re.compile(r'\d{8}T\d{6}Z')

# Both images freeze the trixie suite set; the cadence measures the same suites.
SUITES = (('debian-security', 'trixie-security'),
          ('debian', 'trixie'),
          ('debian', 'trixie-updates'))

# image, Dockerfile, build helper, the base tag the helper resolves to a digest.
# The base tag's inventory is what the finished image starts from.
IMAGES = (
    ('voice', 'containers/voice/Dockerfile', 'scripts/build-voice-image.sh',
     'python:3.12-slim-trixie'),
    ('asterisk', 'containers/asterisk/Dockerfile', 'scripts/build-images.sh',
     'debian:trixie-slim'),
)

# Every place the reviewed date lives. Missing one of these means the discovery
# broke, so the run refuses instead of moving a subset of the date.
PINNED_FILES = ('containers/voice/Dockerfile',
                'containers/asterisk/Dockerfile',
                'scripts/build-images.sh',
                'scripts/build-voice-image.sh',
                'scripts/verify_voice_security.py',
                'tests/test_apt_snapshot_config.py',
                'docs/ci-images.md')

MIDNIGHT_SEARCH_LIMIT = 60
HOURLY_FALLBACK_HOURS = (0, 3, 6, 12, 24)
HTTP_ATTEMPTS = 3


class CadenceError(RuntimeError):
    """The measurement cannot reach a conclusion, so no change may be made."""


def log(message):
    print(message, file=sys.stderr)


# ---------------------------------------------------------------- package data

def parse_index(data):
    """Parse a binary-amd64 Packages index into name -> package fields."""
    text = data.decode('utf-8', 'replace')
    packages = {}
    for stanza in text.split('\n\n'):
        if not stanza.strip():
            continue
        fields = {}
        for line in stanza.splitlines():
            if line.startswith((' ', '\t')) or not line.strip():
                continue
            key, _, value = line.partition(':')
            fields[key.strip()] = value.strip()
        name = fields.get('Package')
        version = fields.get('Version')
        if not name or not version:
            raise CadenceError('Malformed package stanza in an archive index')
        packages[name] = {'version': version,
                          'source': (fields.get('Source') or name).split(' ')[0]}
    if not packages:
        raise CadenceError('Empty archive index')
    return packages


def _order(character):
    if character.isdigit():
        return 0
    if character.isalpha():
        return ord(character)
    if character == '~':
        return -1
    return ord(character) + 256


def _compare_fragment(left, right):
    i = j = 0
    while i < len(left) or j < len(right):
        while ((i < len(left) and not left[i].isdigit())
               or (j < len(right) and not right[j].isdigit())):
            left_order = _order(left[i]) if i < len(left) else 0
            right_order = _order(right[j]) if j < len(right) else 0
            if left_order != right_order:
                return -1 if left_order < right_order else 1
            i += 1
            j += 1
        while i < len(left) and left[i] == '0':
            i += 1
        while j < len(right) and right[j] == '0':
            j += 1
        first_difference = 0
        while (i < len(left) and left[i].isdigit()
               and j < len(right) and right[j].isdigit()):
            if not first_difference:
                first_difference = ord(left[i]) - ord(right[j])
            i += 1
            j += 1
        if i < len(left) and left[i].isdigit():
            return 1
        if j < len(right) and right[j].isdigit():
            return -1
        if first_difference:
            return 1 if first_difference > 0 else -1
    return 0


def compare_versions(left, right):
    """Compare Debian versions by epoch, upstream version and Debian revision."""
    def split(value):
        epoch = 0
        rest = value
        if ':' in rest:
            head, _, rest = rest.partition(':')
            if not head.isdigit():
                raise CadenceError('Unusable Debian version: ' + value)
            epoch = int(head)
        upstream, separator, revision = rest.rpartition('-')
        if not separator:
            return epoch, rest, ''
        return epoch, upstream, revision

    left_epoch, left_upstream, left_revision = split(left)
    right_epoch, right_upstream, right_revision = split(right)
    if left_epoch != right_epoch:
        return -1 if left_epoch < right_epoch else 1
    difference = _compare_fragment(left_upstream, right_upstream)
    if difference:
        return difference
    return _compare_fragment(left_revision, right_revision)


def moved_binaries(pinned, live):
    """Return the binaries whose index entry differs between the two dates."""
    moved = []
    for name in sorted(set(pinned) | set(live)):
        were = pinned.get(name)
        now = live.get(name)
        if were and now and were['version'] == now['version']:
            continue
        if were is None:
            direction = 'new'
        elif now is None:
            direction = 'withdrawn'
        else:
            direction = 'moved'
        moved.append({'package': name,
                      'source': (now or were)['source'],
                      'pinned_version': were['version'] if were else None,
                      'live_version': now['version'] if now else None,
                      'direction': direction})
    return moved


# ------------------------------------------------------------------- discovery

def find_pin(root):
    """Read the reviewed snapshot date from the image labels alone."""
    found = set()
    for _, dockerfile, _, _ in IMAGES:
        text = (root / dockerfile).read_text()
        for match in re.finditer(re.escape(PIN_LABEL) + r'="([^"]+)"', text):
            if not TIMESTAMP.fullmatch(match.group(1)):
                raise CadenceError('Unusable snapshot label in ' + dockerfile)
            found.add(match.group(1))
    if len(found) != 1:
        raise CadenceError('The image labels disagree about the reviewed '
                           'snapshot date: ' + ', '.join(sorted(found)))
    return found.pop()


def pinned_files(root, pin):
    """Return every tracked file that carries the reviewed date."""
    try:
        output = subprocess.run(['git', '-C', str(root), 'grep', '-l', '-F',
                                 '--', pin],
                                check=True, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=60).stdout
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:
            raise CadenceError('No tracked file carries the reviewed date') from error
        raise
    files = output.decode().split()
    missing = [name for name in PINNED_FILES if name not in files]
    if missing:
        raise CadenceError('The reviewed date is missing from where it lives: '
                           + ', '.join(missing))
    return files


def rewrite_pin(root, pin, candidate):
    """Move the reviewed date in every tracked file that carries it."""
    changed = []
    for name in pinned_files(root, pin):
        path = root / name
        path.write_text(path.read_text().replace(pin, candidate))
        changed.append(name)
    return changed


# --------------------------------------------------------------- archive access

class Archive:
    """Read-only access to the snapshot service and the live security archive."""

    def __init__(self):
        self.digests = {}

    @staticmethod
    def url(timestamp, archive, suite):
        if timestamp is None:
            return f'{LIVE_SECURITY_ROOT}/dists/{suite}/main/binary-amd64/Packages.xz'
        return (f'{SNAPSHOT_ROOT}/{archive}/{timestamp}/dists/{suite}/'
                'main/binary-amd64/Packages.xz')

    def _raw(self, url):
        """Read one index once, recording the bytes that were measured."""
        if url in self.digests:
            return self.digests[url]['raw']
        request = urllib.request.Request(
            url, headers={'User-Agent': 'cisco-home-telephony-snapshot-cadence'})
        for attempt in range(1, HTTP_ATTEMPTS + 1):
            try:
                with urllib.request.urlopen(request, timeout=180) as response:
                    raw = response.read()
                break
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                if attempt == HTTP_ATTEMPTS:
                    raise CadenceError(f'Could not read {url}: {error}') from error
                time.sleep(2 * attempt)
        else:  # pragma: no cover - defensive
            raise CadenceError('Could not read ' + url)
        self.digests[url] = {'url': url, 'bytes': len(raw),
                             'sha256': hashlib.sha256(raw).hexdigest(),
                             'raw': raw}
        return raw

    def index(self, timestamp, archive, suite):
        url = self.url(timestamp, archive, suite)
        try:
            return parse_index(lzma.decompress(self._raw(url)))
        except lzma.LZMAError as error:
            raise CadenceError('Unusable compressed index from ' + url) from error

    def evidence(self, timestamp, archive, suite):
        """The quotable evidence of one index: where it came from and its digest."""
        self._raw(self.url(timestamp, archive, suite))
        recorded = dict(self.digests[self.url(timestamp, archive, suite)])
        recorded.pop('raw')
        return recorded

    def advisories(self):
        """Read the advisory list only to name advisories, never to decide."""
        try:
            raw = self._raw(DSA_LIST_URL)
        except CadenceError as error:
            log('advisory names unavailable: ' + str(error))
            return {}
        return parse_advisories(raw.decode('utf-8', 'replace'))


def parse_advisories(text):
    """Map (source package, trixie version) to the advisory that published it."""
    advisories = {}
    current = None
    for line in text.splitlines():
        heading = re.match(r'^\[(?P<date>[^\]]+)\] (?P<id>DSA-\d+-\d+) '
                           r'(?P<source>\S+)', line)
        if heading:
            current = {'id': heading.group('id'), 'date': heading.group('date')}
            continue
        if current is None:
            continue
        entry = re.match(r'^\s+\[trixie\] - (\S+) (\S+)\s*$', line)
        if entry:
            advisories[(entry.group(1), entry.group(2))] = current
    return advisories


# ----------------------------------------------------------- installed packages

def parse_dockerfile_installs(text):
    """Return the base tag and specs the final stage installs from the snapshot."""
    joined = text.replace('\\\n', ' ')
    lines = joined.splitlines()
    stage_starts = [index for index, line in enumerate(lines)
                    if line.startswith('FROM ')]
    if not stage_starts:
        raise CadenceError('No build stage found')
    final_stage = '\n'.join(lines[stage_starts[-1]:])
    specs = []
    for line in final_stage.splitlines():
        if not line.startswith('RUN '):
            continue
        for command in re.finditer(r'apt-get [^&;|\n]*', line):
            tokens = command.group(0).split()
            if 'install' not in tokens:
                continue
            # A transaction with its own source list reads a different snapshot
            # and belongs to its own control, not to this one.
            if any('sourcelist' in token or token == '--only-upgrade'
                   for token in tokens):
                continue
            arguments = tokens[tokens.index('install') + 1:]
            specs.extend(argument for argument in arguments
                         if not argument.startswith('-'))
    if not specs:
        raise CadenceError('The final build stage installs nothing from the '
                           'reviewed snapshot')
    return specs


def _docker(command, script, timeout=900):
    try:
        return subprocess.run(['docker', *command], input=script.encode(),
                              check=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=timeout)
    except FileNotFoundError as error:
        raise CadenceError('Docker is required to resolve installed packages') from error
    except subprocess.CalledProcessError as error:
        tail = (error.stderr or b'').decode('utf-8', 'replace').strip().splitlines()
        raise CadenceError('Could not resolve installed packages: '
                           + ' | '.join(tail[-3:])) from error


def installed_packages(base_image, specs, pin, runner=_docker):
    """Resolve the Debian package names one image installs at the pinned date.

    The base image supplies the inventory it ships with; apt resolves the final
    stage's own install line against the same archive the build uses. The result
    is the Debian package set the finished image would carry, measured without
    building it.
    """
    sources = '\n'.join((
        f'deb [check-valid-until=no] {SNAPSHOT_PLAIN}/debian/{pin} trixie main',
        f'deb [check-valid-until=no] {SNAPSHOT_PLAIN}/debian/{pin} '
        'trixie-updates main',
        f'deb [check-valid-until=no] {SNAPSHOT_PLAIN}/debian-security/{pin} '
        'trixie-security main'))
    script = f"""set -eu
rm -f /etc/apt/sources.list /etc/apt/sources.list.d/debian.sources
cat > /etc/apt/sources.list <<'CADENCE_SOURCES'
{sources}
CADENCE_SOURCES
apt-get -o Acquire::Retries=2 -o Acquire::http::Timeout=60 update \
    2> /tmp/cadence-update.log || true
cat /tmp/cadence-update.log
if grep -q 'Failed to fetch' /tmp/cadence-update.log; then
    echo '###INCOMPLETE###'
fi
echo '###BASE###'
dpkg-query -W -f='${{Package}}\\n'
echo '###PLAN###'
apt-get -s install -y --no-install-recommends {' '.join(specs)}
"""
    result = runner(['run', '--rm', '-i', '--platform', 'linux/amd64',
                     '--entrypoint', 'sh', base_image, '-s'], script)
    output = result.stdout.decode('utf-8', 'replace')
    if '###INCOMPLETE###' in output:
        raise CadenceError('The pinned archive index was not fully fetched for '
                           'the ' + base_image + ' resolution')
    if '###BASE###' not in output or '###PLAN###' not in output:
        raise CadenceError('Incomplete package resolution for ' + base_image)
    _, _, remainder = output.partition('###BASE###')
    base_text, _, plan_text = remainder.partition('###PLAN###')
    names = {line.strip() for line in base_text.splitlines() if line.strip()}
    for line in plan_text.splitlines():
        match = re.match(r'^Inst (\S+) \(', line)
        if match:
            names.add(match.group(1))
    if not names:
        raise CadenceError('Empty package inventory for ' + base_image)
    return names


def image_inventories(root, pin, runner=_docker):
    """Resolve every image's installed Debian package names at the pinned date."""
    inventories = {}
    for name, dockerfile, helper, base_image in IMAGES:
        helper_text = (root / helper).read_text()
        if base_image not in helper_text:
            raise CadenceError(f'{helper} no longer resolves {base_image}, so the '
                               'cadence would measure the wrong base image')
        specs = parse_dockerfile_installs((root / dockerfile).read_text())
        log(f'{name}: resolving {len(specs)} declared packages on {base_image}')
        inventories[name] = installed_packages(base_image, specs, pin, runner)
    return inventories


# --------------------------------------------------------------- date selection

def snapshot_timestamps(pin, now):
    """Candidate snapshot dates, earliest first: midnights, then the last hours."""
    start = calendar.timegm(time.strptime(pin, '%Y%m%dT%H%M%SZ'))
    end = calendar.timegm(now)
    day = 86400
    earliest = (start // day + 1) * day
    for step in range(MIDNIGHT_SEARCH_LIMIT):
        stamp = earliest + step * day
        if stamp > end:
            break
        yield time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(stamp)), 'midnight'
    last_hour = end // 3600 * 3600
    for hours in HOURLY_FALLBACK_HOURS:
        stamp = last_hour - hours * 3600
        if stamp <= start:
            break
        yield time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(stamp)), 'hourly'


def serves(index, package, version):
    """True when the index carries a version at least as new as the fixed one."""
    entry = index.get(package)
    return bool(entry) and compare_versions(entry['version'], version) >= 0


def earliest_serving(timestamp_candidates, needed, archive):
    """The earliest snapshot date that serves every required fixed version."""
    tried = []
    for timestamp, kind in timestamp_candidates:
        index = archive.index(timestamp, 'debian-security', 'trixie-security')
        tried.append(timestamp)
        missing = [entry['package'] for entry in needed
                   if not serves(index, entry['package'], entry['live_version'])]
        if not missing:
            return timestamp, kind, tried
        log(f'{timestamp} ({kind}) still lacks ' + ', '.join(missing))
    return None, None, tried


def declared_pins(specs):
    """The exact package pins a Dockerfile states, as (package, version)."""
    pins = []
    for spec in specs:
        name, separator, version = spec.partition('=')
        if separator and version:
            pins.append((name, version))
    return pins


def unresolved_pins(candidate, pins, archive):
    """The declared pins the candidate date does not serve unchanged."""
    indexes = [archive.index(candidate, archive_name, suite)
               for archive_name, suite in SUITES]
    unresolved = []
    for name, version in pins:
        served = sorted({index[name]['version'] for index in indexes if name in index})
        if version not in served:
            unresolved.append({'package': name, 'pinned': version,
                               'served': served or None})
    return unresolved


# ------------------------------------------------------------------- reporting

def source_digest(moved, limit=4):
    """Name the source packages that moved, with the version each one left."""
    groups = {}
    for entry in moved:
        groups.setdefault(entry['source'], []).append(entry)
    parts = []
    for source in sorted(groups):
        entries = groups[source]
        old = {entry['pinned_version'] for entry in entries}
        new = {entry['live_version'] for entry in entries}
        if old == {None}:
            change = f'{sorted(version for version in new if version)[0]} new'
        elif new == {None}:
            change = 'withdrawn'
        elif len(old) == 1 and len(new) == 1:
            change = f'{next(iter(old))}->{next(iter(new))}'
        else:
            change = 'several versions'
        count = f' ({len(entries)} binaries)' if len(entries) > 1 else ''
        parts.append(f'{source} {change}{count}')
    if len(parts) > limit:
        parts = parts[:limit] + [f'+{len(parts) - limit} more']
    return ', '.join(parts)


def summarise(pin, moved, inventories, needed, evidence, candidate=None):
    """One line a scheduled run can print, whether or not anything changed."""
    if not moved:
        return (f'Debian snapshot {pin}: the trixie-security index is unchanged '
                f'({evidence["pinned"]["bytes"]} B, '
                f'{evidence["pinned_binaries"]} binaries); no bump needed.')
    if not needed:
        return (f'Debian snapshot {pin}: {len(moved)} trixie-security binaries '
                f'moved ({source_digest(moved)}); none is installed by the '
                f'{len(inventories)} images; no bump needed.')
    return (f'Debian snapshot {pin}: {len(moved)} trixie-security binaries moved '
            f'({source_digest(moved)}); '
            f'{len(needed)} installed by the images need a newer archive '
            f'({", ".join(entry["package"] for entry in needed)}); bump '
            f'warranted, candidate {candidate}.')


def job_summary(report):
    """The rendered run summary: the line, then the whole index diff."""
    lines = ['## Debian snapshot cadence', '', report['summary'], '']
    moved = report.get('moved') or []
    if moved:
        lines.extend([
            f'| binary | source | `trixie-security` at `{report["pin"]}` '
            '| live | installed by | advisory |',
            '| --- | --- | --- | --- | --- | --- |'])
        for entry in moved:
            images = ', '.join(entry.get('images') or []) or 'not installed'
            lines.append(f'| `{entry["package"]}` | `{entry["source"]}` '
                         f'| `{entry["pinned_version"] or "absent"}` '
                         f'| `{entry["live_version"] or "withdrawn"}` '
                         f'| {images} | {entry.get("advisory") or ""} |')
        lines.append('')
    if report.get('warranted'):
        lines.extend([f'Candidate date `{report["candidate"]}` serves every fixed '
                      'version and still serves every pinned version. The date is '
                      'moved in a draft pull request, which its own CI verifies.',
                      ''])
    elif report.get('blocked'):
        lines.extend([report['blocked'] + '.', ''])
    return '\n'.join(lines).rstrip('\n') + '\n'


def pr_body(pin, candidate, needed, moved, inventories, evidence, advisories,
            pins):
    """The pull request body: archive evidence, then what verifies it."""
    lines = [f'The reviewed Debian snapshot moves from `{pin}` to `{candidate}`.',
             '',
             'The image scan gate blocks on distributor-fixed HIGH/CRITICAL '
             'findings, so a date that predates a security upload for an '
             'installed package reddens every pull request. This date was chosen '
             'by measuring the archive, not by reading advisory titles.',
             '',
             '## Archive evidence',
             '',
             f'- `trixie-security` at `{pin}`: {evidence["pinned"]["bytes"]} B, '
             f'{evidence["pinned_binaries"]} binaries, '
             f'`sha256:{evidence["pinned"]["sha256"]}`',
             f'- live `trixie-security`: {evidence["live"]["bytes"]} B, '
             f'{evidence["live_binaries"]} binaries, '
             f'`sha256:{evidence["live"]["sha256"]}`',
             f'- binaries that moved between them: {len(moved)}',
             f'- installed by the images '
             f'({", ".join(sorted(inventories))}): {len(needed)} of them',
             '',
             f'| package | image | source | `trixie-security` at `{pin}` '
             '| live | advisory |',
             '| --- | --- | --- | --- | --- | --- |']
    for entry in needed:
        advisory = advisories.get((entry['source'], entry['live_version']))
        named = (f'{advisory["id"]} ({advisory["date"]})' if advisory
                 else 'not in the advisory list')
        lines.append(f'| `{entry["package"]}` '
                     f'| {" ".join(sorted(entry["images"]))} '
                     f'| `{entry["source"]}` '
                     f'| `{entry["pinned_version"] or "absent"}` '
                     f'| `{entry["live_version"]}` | {named} |')
    lines.extend([
        '',
        f'## Why `{candidate}`',
        '',
        f'- Every fixed version above is served there: '
        f'`sha256:{evidence["candidate"]["sha256"]}`, '
        f'{evidence["candidate"]["bytes"]} B '
        f'(`{evidence["candidate"]["url"]}`).',
        f'- The {len(pins)} exact package pins the Dockerfiles state still resolve '
        'to the same version there, so no pin moves with the date.',
        '',
        '## Verification',
        '',
        'Nothing was built or scanned to open this pull request. Its own CI is the '
        'verification: `images` rebuilds the voice and PBX images and runs the '
        'scanner gate, `build` and `Wake gate` do the same for the optional wake '
        'image, and `validate` runs the tests that read this date.',
        '',
        'Draft on purpose: the cadence never merges. Marking it ready hands it to '
        'the repository approval and auto-merge path once those checks are green.',
        '',
        'Only the reviewed snapshot date moved; the scan policy, the verifier and '
        'its suppressions are untouched.',
    ])
    return '\n'.join(lines) + '\n'


# ------------------------------------------------------------------------ main

def build_report(root, pin=None, now=None, archive=None, runner=_docker,
                 write=False):
    """Measure the archive, decide, and optionally move the reviewed date."""
    root = Path(root)
    pin = pin or find_pin(root)
    if not TIMESTAMP.fullmatch(pin):
        raise CadenceError('Unusable reviewed date: ' + pin)
    now = now or time.gmtime()
    archive = archive or Archive()

    pinned_index = archive.index(pin, 'debian-security', 'trixie-security')
    live_index = archive.index(None, 'debian-security', 'trixie-security')
    evidence = {'pinned': archive.evidence(pin, 'debian-security', 'trixie-security'),
                'live': archive.evidence(None, 'debian-security', 'trixie-security'),
                'pinned_binaries': len(pinned_index),
                'live_binaries': len(live_index)}
    moved = moved_binaries(pinned_index, live_index)
    base = {'pin': pin, 'warranted': False, 'candidate': None, 'moved': moved,
            'needed': [], 'evidence': evidence, 'files': []}
    if not moved:
        return {**base, 'installed': {},
                'summary': summarise(pin, moved, {}, [], evidence)}

    inventories = image_inventories(root, pin, runner)
    needed = []
    ignored = []
    for entry in moved:
        images = [name for name, inventory in inventories.items()
                  if entry['package'] in inventory]
        if images:
            needed.append({**entry, 'images': images})
        else:
            ignored.append(entry)
    counts = {name: len(inventory) for name, inventory in inventories.items()}
    if not needed:
        return {**base, 'ignored': ignored, 'installed': counts,
                'summary': summarise(pin, moved, inventories, [], evidence)}

    advisories = archive.advisories()
    for entry in needed:
        advisory = advisories.get((entry['source'], entry['live_version']))
        entry['advisory'] = advisory['id'] if advisory else None

    candidate, kind, tried = earliest_serving(
        snapshot_timestamps(pin, now), needed, archive)
    if candidate is None:
        last = time.strftime('%Y%m%dT%H%M%SZ', now)
        return {**base, 'ignored': ignored, 'installed': counts, 'needed': needed,
                'blocked': 'no snapshot date serves every fixed version yet',
                'summary': (f'Debian snapshot {pin}: {len(needed)} installed '
                            f'binaries need a fix the snapshot service does not '
                            f'serve at any date up to {last}; no bump possible '
                            'yet, waiting for archive ingestion.')}

    pins = sorted({pin for _, dockerfile, _, _ in IMAGES
                   for pin in declared_pins(
                       parse_dockerfile_installs((root / dockerfile).read_text()))})
    unresolved = unresolved_pins(candidate, pins, archive)
    if unresolved:
        raise CadenceError(
            'The reviewed pins do not resolve at ' + candidate + ': '
            + '; '.join(f'{entry["package"]} is pinned at {entry["pinned"]} and '
                        f'the archive serves {entry["served"]}'
                        for entry in unresolved))

    evidence['candidate'] = archive.evidence(candidate, 'debian-security',
                                             'trixie-security')
    evidence['candidate_kind'] = kind
    evidence['dates_tried'] = len(tried)
    files = rewrite_pin(root, pin, candidate) if write else []
    if write:
        remaining = [name for name in files if pin in (root / name).read_text()]
        if remaining:
            raise CadenceError('The reviewed date is still in: '
                               + ', '.join(remaining))
        if find_pin(root) != candidate:
            raise CadenceError('The image labels do not carry the candidate date '
                               'after the rewrite')
    report = {**base, 'warranted': True, 'candidate': candidate,
              'needed': needed, 'ignored': ignored, 'installed': counts,
              'files': files,
              'summary': summarise(pin, moved, inventories, needed, evidence,
                                   candidate)}
    report['pr_body'] = pr_body(pin, candidate, needed, moved, inventories,
                                evidence, advisories, pins)
    return report


REPORT_DIRECTORY = Path('.build') / 'snapshot-cadence'


def write_reports(report, root):
    """Write the machine-readable report and the rendered summaries.

    The location is fixed rather than taken from an argument: the command must
    not be able to overwrite a file chosen by whoever runs it, and the workflow
    reads the same path every time.
    """
    directory = Path(root) / REPORT_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    machine = {key: value for key, value in report.items() if key != 'pr_body'}
    (directory / 'report.json').write_text(json.dumps(machine, indent=2) + '\n')
    (directory / 'job-summary.md').write_text(job_summary(report))
    if report.get('pr_body'):
        (directory / 'pr-body.md').write_text(report['pr_body'])
    elif (directory / 'pr-body.md').exists():
        (directory / 'pr-body.md').unlink()
    return directory


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--write', action='store_true',
                        help='move the reviewed date in every place it lives')
    parser.add_argument('--verbose', action='store_true',
                        help='print every moved binary')
    arguments = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    try:
        report = build_report(root, write=arguments.write)
    except CadenceError as error:
        log('debian snapshot cadence: ' + str(error))
        print('Debian snapshot cadence could not reach a conclusion: ' + str(error))
        return 1
    if arguments.verbose:
        for entry in report.get('moved', []):
            print(f'  {entry["package"]} {entry["source"]}: '
                  f'{entry["pinned_version"] or "absent"} -> '
                  f'{entry["live_version"] or "withdrawn"} ({entry["direction"]})'
                  + (' installed by ' + ', '.join(entry['images'])
                     if entry.get('images') else ''))
    print(report['summary'])
    directory = write_reports(report, root)
    log('reports written to ' + str(directory))
    if report.get('files'):
        log('moved the reviewed date in: ' + ', '.join(report['files']))
    return 0


if __name__ == '__main__':
    sys.exit(main())
