#!/usr/bin/env python3
"""One-shot, read-only snapshot of allowlisted IPA deployment archive facts."""

import bisect
import datetime as dt
import heapq
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
import tarfile
import tempfile
import time
import zlib


EVENTS_FILE = Path('/run/ironic-events/events.json')
UUID = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}')
UTC = dt.timezone.utc
RETENTION = dt.timedelta(hours=24)
MAX_DEPLOY_SPAN = dt.timedelta(hours=4)
ARCHIVE_AFTER_TEARDOWN = dt.timedelta(minutes=10)
MAX_EVENT_FILE = 8 * 1024 * 1024
MAX_ARCHIVES = 16
MAX_ROWS = 160
MAX_SCAN_SECONDS = 5


def load_archive_reader():
    # Python -I excludes the script directory from imports. Load the trusted
    # sibling file explicitly without adding a writable path to sys.path.
    path = Path(__file__).with_name('ipa_archive.py')
    spec = importlib.util.spec_from_file_location('ipa_archive', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_time(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def read_event_data():
    try:
        fd = os.open(EVENTS_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                return None
            data = source.read(MAX_EVENT_FILE + 1)
        if len(data) > MAX_EVENT_FILE:
            return None
        document = json.loads(data)
    except (OSError, ValueError, RecursionError):
        return None
    if isinstance(document, dict):
        document = document.get('events')
    return document if isinstance(document, list) else None


def deployment_windows(data):
    starts = {}
    teardowns = {}
    for event in data:
        if not isinstance(event, dict):
            continue
        node = event.get('node')
        if not isinstance(node, str) or not UUID.fullmatch(node):
            continue
        moment = parse_time(event.get('time'))
        if moment is None:
            continue
        if event.get('step') == 'write_image' and event.get('outcome') == 'start':
            starts.setdefault(node, set()).add(moment)
        if event.get('step') == 'tear_down_agent':
            teardowns.setdefault(node, set()).add(moment)

    result = {}
    for node, dates in starts.items():
        ordered = sorted(dates)
        closes = sorted(teardowns.get(node, ()))
        windows = []
        for index, start in enumerate(ordered):
            end = start + MAX_DEPLOY_SPAN
            if index + 1 < len(ordered):
                end = min(end, ordered[index + 1])
            teardown = bisect.bisect_left(closes, start)
            if teardown < len(closes) and closes[teardown] < end:
                end = min(end, closes[teardown] + ARCHIVE_AFTER_TEARDOWN)
            windows.append((start, end))
        result[node] = windows
    return result


def archive_candidates(reader, now, windows):
    with os.scandir(reader.DEPLOY_DIR) as entries:
        for entry in entries:
            match = reader.ARCHIVE_NAME.fullmatch(entry.name)
            if not match or not entry.is_file(follow_symlinks=False):
                continue
            try:
                created = dt.datetime.strptime(match[1], '%Y-%m-%d-%H-%M-%S').replace(tzinfo=UTC)
            except ValueError:
                continue
            if not now - RETENTION <= created <= now + dt.timedelta(minutes=2):
                continue
            node = entry.name[:36]
            if windows is None:
                start, end = now - RETENTION, now + dt.timedelta(minutes=2)
            else:
                matched = next((span for span in windows.get(node, ()) if span[0] <= created < span[1]), None)
                if matched is None:
                    continue
                start, end = matched
            yield created, entry.name, node, start, end


def ipa_records(data):
    """Yield the safely parsed archive events that fit known deployment windows."""
    try:
        reader = load_archive_reader()
        now = dt.datetime.now(UTC)
        windows = deployment_windows(data) if isinstance(data, list) else None
        candidates = heapq.nlargest(MAX_ARCHIVES, archive_candidates(reader, now, windows))
    except (OSError, ValueError, ImportError, AttributeError):
        return

    deadline = time.monotonic() + MAX_SCAN_SECONDS
    events = []
    seen = set()
    for archived, name, node, start, end in candidates:
        if len(events) >= MAX_ROWS or time.monotonic() >= deadline:
            break
        try:
            facts = reader.read_archive(name)
        except (OSError, EOFError, ValueError, tarfile.TarError, zlib.error):
            continue
        for fact in facts:
            moment = parse_time(fact['time'])
            if moment is None or not start <= moment < end:
                continue
            key = (node, fact['time'], fact['step'], fact['message'])
            if key in seen:
                continue
            seen.add(key)
            events.append({**fact, 'source': 'IPA 归档', 'node': node, 'level': 'info',
                           'archived': int(archived.timestamp()),
                           'detail': '', 'request_id': ''})
            if len(events) >= MAX_ROWS:
                break
    yield from sorted(events, key=lambda event: (event['time'], event['node'], event['step'], event['message']))


def main():
    if sys.argv[1:]==['--snapshot']:
        directory=Path('/run/skyline-ipa-archive')
        # A separate, unprivileged process binds records to conductor steps.
        with tempfile.NamedTemporaryFile(dir=directory, delete=False, mode='w', encoding='utf-8') as out:
            json.dump(list(ipa_records(None)),out,ensure_ascii=False)
            os.fchmod(out.fileno(),0o640)
        os.replace(out.name,directory/'events.json')
        return
    print(json.dumps(list(ipa_records(read_event_data())), ensure_ascii=False))


if __name__ == '__main__':
    main()
