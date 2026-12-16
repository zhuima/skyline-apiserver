"""Skyline power history. One append-only systemd writer, scoped relay readers.

The only input is the local collector's already sanitized, fixed-schema feed.
No BMC calls, API credentials, raw journal records or browser storage.
"""
import base64
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qsl
from uuid import UUID

FEED = Path('/run/ironic-events/events.json')
WATERMARK = Path('/run/skyline-power/checkpoint')
ID = r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}'
SOURCES = {'Ironic API': ('accepted', 'rejected'),
           'Ironic': ('request', 'success', 'failed'),
           'Redfish': ('sent', 'ack', 'warning', 'failed')}
ORDER = ('request', 'accepted', 'sent', 'ack', 'warning', 'failed', 'success', 'rejected')
FIELDS = ('node', 'time', 'request_id', 'source', 'power_phase', 'power_action',
          'message', 'detail', 'level')
ACTIONS = ('', 'power on', 'power off', 'soft power off', 'rebooting', 'soft rebooting')
HOUR = 3600000
READERS = threading.BoundedSemaphore(6)


class HistoryUnavailable(Exception):
    pass


def database(sql, writer=False):
    # Stock client, no Python DB driver on this host. The server verifies the
    # caller's Unix identity. SQL goes over stdin, never through a shell/argv.
    cmd = ['/usr/bin/mariadb', '--no-defaults', '--protocol=socket',
           '--socket=/run/mysqld/mysqld.sock', '--connect-timeout=2',
           '--user=' + ('skyline-power' if writer else 'os-web-baremetal'),
           '--batch', '--raw', '--skip-column-names', '--default-character-set=utf8mb4',
           '--database=skyline_ops']
    try:
        result = subprocess.run(cmd, input=sql.encode('ascii'), stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, check=True, timeout=4)
        return result.stdout.decode('ascii').splitlines()
    except (OSError, ValueError, subprocess.SubprocessError):
        raise HistoryUnavailable() from None


def millis(stamp):
    when = dt.datetime.fromisoformat(stamp)
    if when.tzinfo is None or when.year < 2000:
        raise ValueError()
    return round(when.timestamp()*1000)


def sanitize(row):
    if not isinstance(row, dict) or not row.get('power_phase'):
        return
    data = {field: row.get(field) for field in FIELDS}
    if (not all(isinstance(s, str) and len(s) <= 256 for s in data.values())
            or not re.fullmatch(ID, data['node'])
            or not re.fullmatch('(?:req-'+ID+')?', data['request_id'])
            or data['power_phase'] not in SOURCES.get(data['source'], ())
            or data['power_action'] not in ACTIONS
            or data['level'] not in ('info', 'warn', 'error')
            or not data['message']):
        raise ValueError()
    for field in ('message', 'detail'):
        if re.search(r'[\x00-\x1f]|password|secret|token|cookie|authorization|://',
                     data[field], re.I):
            raise ValueError()
    millis(data['time'])
    return data


def encode(row):
    raw = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    key = hashlib.sha256(raw).hexdigest()
    node = UUID(row['node']).hex
    stamp = millis(row['time'])
    anchor = int(row['power_phase'] in ('accepted', 'rejected'))
    return key, f"(X'{node}',{stamp},{anchor},X'{key}',X'{raw.hex()}')"


def save(document, seen):
    # Replay every row on startup. Hash the entire fact, not request_id which
    # is shared by many stages and can recur on other tasks and nodes.
    invalid = False
    pending = {}
    for row in document['events']:
        try:
            data = sanitize(row)
            if data:
                key, value = encode(data)
                pending[key] = value
        except (ValueError, OverflowError, TypeError):
            invalid = True
    fresh = [value for key, value in pending.items() if key not in seen]
    for offset in range(0, len(fresh), 128):
        database('INSERT IGNORE INTO power_events(node,at_ms,anchor,event_id,fact) VALUES ' +
                 ','.join(fresh[offset:offset+128])+';', writer=True)
    if invalid:
        raise ValueError('Invalid event')
    return set(pending)


def ingest(path, seen):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError()
        document = json.loads(stream.read(4*1024*1024))
    if (not isinstance(document, dict) or not isinstance(document.get('events'), list)
            or len(document['events']) > 900):
        raise ValueError()
    stamp = document['generated_at']
    millis(stamp)
    seen = save(document, seen)
    tmp = WATERMARK.with_suffix('.next')
    tmp.write_text(stamp, encoding='ascii')
    os.replace(tmp, WATERMARK)
    return seen


def run():
    seen, previous, failed = set(), None, False
    while True:
        try:
            current = FEED.stat().st_mtime_ns
            if current != previous:
                seen = ingest(FEED, seen)
                previous = current
            if failed:
                print('Power archive recovered', flush=True)
                failed = False
        except (HistoryUnavailable, OSError, TypeError, KeyError, ValueError,
                OverflowError, RecursionError) as error:
            if not failed:
                print('Power archive delayed:', type(error).__name__, flush=True)
                failed = True
        time.sleep(2 if failed else 0.75)


def cursor(uid, last):
    stamp, digest = last
    raw = UUID(uid).bytes + stamp.to_bytes(8, 'big') + bytes.fromhex(digest)
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def parse_args(path, query):
    match = re.fullmatch('/site-power-history/('+ID+')', path)
    if not match:
        raise ValueError()
    uid = match[1]
    pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2) if query else []
    args = dict(pairs)
    if len(args) != len(pairs) or args.keys() - {'before', 'limit'}:
        raise ValueError()
    value = args.get('limit', '20')
    if not re.fullmatch('[1-9]|[1-4][0-9]|50', value):
        raise ValueError()
    before = None
    if 'before' in args:
        code = args['before']
        if not re.fullmatch('[A-Za-z0-9_-]{75}', code):
            raise ValueError()
        raw = base64.urlsafe_b64decode(code+'=')
        before = (int.from_bytes(raw[16:24], 'big'), raw[24:].hex())
        if cursor(uid, before) != code:
            raise ValueError()
    return uid, int(value), before


def group(events, selected):
    """Follow Skyline's accepted/rejected operation boundaries. A rejected
    second request must not steal the first operation's conductor reply."""
    events.sort(key=lambda t: (t[0], ORDER.index(t[2]['power_phase']), t[1]))
    requests, groups = {}, {}
    active = None
    for at, key, data in events:
        phase = data['power_phase']
        action, req = data['power_action'], data['request_id']
        if phase == 'request':
            if req:
                requests[req] = at, data
        elif phase in ('accepted', 'rejected'):
            rpc = requests.pop(req, None)
            rows = []
            if rpc and at-rpc[0] <= HOUR:
                rows.append(rpc[1])
            rows.append(data)
            if key in selected:
                groups[key] = rows
            if phase == 'accepted':
                active = rows
                start = millis(rows[0]['time'])
                target = rows[0]['power_action'] or action
        elif active and at-start <= HOUR:
            if action and target and action != target:
                continue
            target = target or action
            active.append(data)
            if phase in ('success', 'failed'):
                active = None
    return [event for key in selected for event in groups[key]]


def page(uid, limit, before):
    # Page by complete API operations rather than rows. Include both neighboring
    # windows to find the RPC and all worker steps even across a page boundary.
    node = UUID(uid).hex
    condition = ''
    if before:
        stamp, digest = before
        digest = bytes.fromhex(digest).hex()
        condition = (f" AND (at_ms < {int(stamp)} OR "
                     f"(at_ms={int(stamp)} AND event_id<X'{digest}'))")
    raw = database(f"SELECT at_ms,HEX(event_id) FROM power_events "
                   f"WHERE node=X'{node}' AND anchor=1{condition} "
                   f"ORDER BY at_ms DESC,event_id DESC LIMIT {int(limit)+1};")
    anchors = [(int(t), h.lower()) for t, h in (row.split('\t') for row in raw)]
    if not anchors:
        return [], None
    more = cursor(uid, anchors[limit-1]) if len(anchors) > limit else None
    anchors = anchors[:limit]
    low, high = anchors[-1][0]-HOUR, anchors[0][0]+HOUR
    facts = database(f"SELECT HEX(event_id),HEX(fact) FROM power_events "
                     f"WHERE node=X'{node}' AND at_ms BETWEEN {low} AND {high} LIMIT 8193;")
    if len(facts) > 8192:
        raise HistoryUnavailable()
    events = []
    for fact in facts:
        key, raw = fact.split('\t')
        data = sanitize(json.loads(bytes.fromhex(raw)))
        if not data or data['node'] != uid or encode(data)[0] != key.lower():
            raise HistoryUnavailable()
        events.append((millis(data['time']), key.lower(), data))
    return group(events, [digest for _, digest in anchors]), more


BOOT_WINDOW = 600000
STARTS_OS = ('power on', 'soft rebooting', 'rebooting')


def boot_times(uid, events, now_ms):
    """Join evidence by the exact accepted fact, not by a name or nearby time."""
    starts, anchors = {}, {}
    for row in events:
        rid, phase = row['request_id'], row['power_phase']
        if phase == 'request':
            starts[rid] = row
        elif phase in ('accepted', 'rejected'):
            rpc = starts.pop(rid, None)
            if phase != 'accepted' or not rpc or not rid or rpc['power_action'] not in STARTS_OS:
                continue
            anchors[encode(row)[0]] = (row, millis(rpc['time']))
    if not anchors:
        return []
    ids = ','.join("X'"+key+"'" for key in anchors)
    node = UUID(uid).hex
    sql = f"""SELECT HEX(p.event_id),COALESCE(j.shutdown_ms,0),COALESCE(j.ssh_listen_ms,0),
        COALESCE(j.multi_user_ms,0),COALESCE(d.at_ms,0),COALESCE(u.at_ms,0)
        FROM power_events p LEFT JOIN power_boot_journal j USING(node,event_id)
        LEFT JOIN power_ssh_observations d ON (p.node=d.node AND p.event_id=d.event_id AND d.phase='unavailable')
        LEFT JOIN power_ssh_observations u ON (p.node=u.node AND p.event_id=u.event_id AND u.phase='observed')
        WHERE p.node=X'{node}' AND p.anchor=1 AND p.event_id IN ({ids});"""

    def iso(ms):
        return dt.datetime.fromtimestamp(ms/1000, dt.timezone.utc).isoformat(timespec='milliseconds')

    result = []
    for line in database(sql):
        key, *columns = line.split('\t')
        row, start = anchors[key.lower()]
        shutdown, listen, multi, down, up = map(int, columns)
        cutoff = start + BOOT_WINDOW
        valid_end = min(now_ms, cutoff)
        item = dict(node=uid, request_id=row['request_id'], accepted_at=row['time'],
                    status='timeout' if now_ms >= cutoff else 'pending')
        if (start < min(listen, multi) and max(listen, multi) <= valid_end and
                (not shutdown or start < shutdown < min(listen, multi))):
            item.update(status='verified', ssh_listen_at=iso(listen), multi_user_at=iso(multi))
            if shutdown:
                item['shutdown_at'] = iso(shutdown)
        elif start < down <= valid_end:
            item['unavailable_at'] = iso(down)
            if down < up <= valid_end:
                item.update(status='observed', ssh_observed_at=iso(up))
        result.append(item)
    return result


def read_history(uid, limit, before):
    if not READERS.acquire(timeout=0.25):
        raise HistoryUnavailable()
    try:
        now = dt.datetime.now(dt.timezone.utc)
        try:
            stamp = WATERMARK.read_text(encoding='ascii')
            healthy = -5000 <= now.timestamp()*1000 - millis(stamp) < 30000
        except (OSError, ValueError, OverflowError):
            stamp, healthy = now.isoformat(timespec='milliseconds'), False
        events, more = page(uid, limit, before)
        try:
            boots = boot_times(uid, events, int(now.timestamp()*1000))
        except HistoryUnavailable:
            # Keep the original power timeline readable during a partial outage.
            boots, healthy = [], False
        body = dict(events=events, generated_at=stamp, healthy=healthy, next=more, boots=boots)
        return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode()
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        raise HistoryUnavailable() from None
    finally:
        READERS.release()


if __name__ == '__main__':
    if sys.argv[1:] == ['--seed']:
        save(json.load(sys.stdin), set())
    else:
        run()
