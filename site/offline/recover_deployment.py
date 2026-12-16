#!/usr/bin/python3
"""Rebuild one bounded Ironic deployment from local logs. Writes only to stdout."""
import argparse
import datetime as dt
import gzip
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid


# python3 -IB deliberately omits the script directory from sys.path.
spec = importlib.util.spec_from_file_location('collector', Path(__file__).resolve().with_name('collector.py'))
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)
UTC = dt.timezone.utc
BEGIN = re.compile(r'(?:available|active|deploy failed|error) → deploying')
RUNNING = {'deploying', 'wait call-back', 'deploy wait'}
TERMINAL = {'active', 'deploy failed', 'error'}
ROTATION = re.compile(r'access\.log(?:[.-]\d+(?:-\d{2}-\d{2})?)?(?:\.gz)?')
MAX_EVENTS = 8192


class RecoveryError(Exception):
    """Only fixed messages may be exposed to the caller."""


def instant(value):
    if value.endswith('Z'):
        value = value[:-1] + '+00:00'
    stamp = dt.datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError()
    return stamp.astimezone(UTC)


def lines(stream):
    """Discard oversized lines including all continuation chunks."""
    limit = 131072
    while True:
        line = stream.readline(limit + 1)
        if not line:
            break
        if len(line) > limit:
            while line and not line.endswith(b'\n'):
                line = stream.readline(limit + 1)
            continue
        yield line


def journal(uid, since, until):
    args = ['/usr/bin/journalctl', '--no-pager', '--quiet', '-u', 'ironic.service',
            '--since', since.strftime('%Y-%m-%d %H:%M:%S.%f UTC'),
            '--until', until.strftime('%Y-%m-%d %H:%M:%S.%f UTC'),
            '--output=json', '--output-fields=MESSAGE,UNIT,_SYSTEMD_UNIT', '--grep', uid]
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          stdin=subprocess.DEVNULL) as proc:
        for line in lines(proc.stdout):
            try:
                obj = json.loads(line)
                if not isinstance(obj, dict) or obj.get('_SYSTEMD_UNIT') != 'ironic.service':
                    continue
                row = collector.parse_journal(obj)
                if row and row['node'] == uid and since <= instant(row['time']) <= until:
                    yield row
            except (TypeError, KeyError, ValueError, OverflowError, OSError, RecursionError):
                continue
        if proc.wait():
            raise RecoveryError('Cannot read the specified Ironic journal interval.')


def http(uid, first, last):
    marker = uid.encode('ascii')
    for path in collector.HTTPBOOT.parent.glob('access.log*'):
        if not ROTATION.fullmatch(path.name):
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(fd, 'rb') as raw:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    continue
                stream = gzip.GzipFile(fileobj=raw) if path.suffix == '.gz' else raw
                with stream:
                    for line in lines(stream):
                        if marker not in line.lower():
                            continue
                        try:
                            row = collector.parse_http(line.decode('utf-8', 'replace'))
                            if row and row['node'] == uid and first <= row['time'] <= last:
                                yield row
                        except (TypeError, ValueError, OverflowError, OSError):
                            continue
        except (OSError, EOFError):
            # Rotated HTTP logs are supplemental, never proof of a state change.
            continue


def recover(uid, since, until):
    rows = []
    state = None
    after = None

    def add(row):
        if len(rows) >= MAX_EVENTS:
            raise RecoveryError('Too many deployment events to recover safely.')
        rows.append(row)

    for row in journal(uid, since, until):
        detail = row['detail']
        transition = row['source'] == 'Ironic' and ' → ' in detail
        if transition and BEGIN.fullmatch(detail):
            if state is not None:
                raise RecoveryError('Multiple deployments in interval. Narrow --since and --until.')
            state = 'deploying'
        elif state is None:
            continue
        elif state in TERMINAL:
            if transition and after is None:
                after = row['time']
            continue
        elif transition:
            old, new = detail.split(' → ', 1)
            if old != state or new not in RUNNING | TERMINAL:
                raise RecoveryError('Discontinuous deployment transitions. Check the interval.')
            state = new
        elif row['source'] == 'Ironic' and row['message'] == '节点配置状态变更':
            raise RecoveryError('Unknown transition inside deployment.')
        if row['source'] == 'Ironic API' and not row['message'].startswith('PUT 配置状态'):
            continue
        add(row)
    if state not in TERMINAL:
        raise RecoveryError('A deployment start and terminal transition are both required.')
    first, last = rows[0]['time'], rows[-1]['time']
    if first >= last:
        raise RecoveryError('Ambiguous deployment timestamps.')
    rows.reverse()
    # Derive supplemental records solely from this complete conductor sequence.
    for row in list(collector.archive_records(rows)):
        if row['node'] == uid and first <= row['time'] <= last:
            add(row)
    for row in list(collector.boot_records(rows)):
        if (row['node'] == uid and row['time'] >= last and instant(row['time']) <= until
                and (after is None or row['time'] < after)):
            add(row)
    for row in http(uid, first, last):
        add(row)
    rows.sort(key=lambda row: row['time'], reverse=True)
    return {'generated_at': dt.datetime.now(UTC).isoformat(timespec='milliseconds'), 'events': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--uuid', required=True)
    parser.add_argument('--since', required=True, help='ISO 8601 start, e.g. 2025-01-01T04:00:00Z')
    parser.add_argument('--until', required=True, help='ISO 8601 end with timezone')
    args = parser.parse_args()
    try:
        uid = str(uuid.UUID(args.uuid))
        since, until = instant(args.since), instant(args.until)
        if since >= until:
            raise ValueError()
    except (ValueError, OverflowError):
        raise SystemExit('Invalid UUID or timestamp. Supply an ordered interval with timezones.')
    try:
        result = recover(uid, since, until)
    except RecoveryError as exc:
        raise SystemExit(str(exc)) from None
    except Exception:
        raise SystemExit('Unable to recover deployment from local records.') from None
    json.dump(result, sys.stdout, ensure_ascii=True, separators=(',', ':'))
    sys.stdout.write('\n')


if __name__ == '__main__':
    main()
