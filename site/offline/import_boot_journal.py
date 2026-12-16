"""Compare existing local power event and journal exports for one historical node.
Only writes a new SQL file for review. No live collection or database access.
"""
import argparse
import json
import re
from pathlib import Path
from uuid import UUID

from site_power_history import encode, group, millis, sanitize

NODES = {
    91003: ('10000000-0000-4000-8000-000000000003', 'DEMO00003'),
    91004: ('10000000-0000-4000-8000-000000000004', 'DEMO00004'),
}
WINDOW = 600_000
LISTEN = 'Server listening on 0.0.0.0 port 22.'
MULTI = 'Reached target Multi-User System.'
DOWN = 'Shutting down.'


def local_path(value):
    text = str(value).replace('\\', '/')
    if text.startswith('//') or '://' in text:
        raise ValueError('local files only')
    return Path(value)


def read_export(value):
    path = local_path(value)
    if path.is_symlink() or not path.is_file():
        raise ValueError('expected an existing regular file')
    limit = 32 * 1024 * 1024
    with path.open('rb') as stream:
        data = stream.read(limit+1)
    if not data or len(data) > limit:
        raise ValueError('expected a nonempty export of at most 32 MiB')
    return data.decode('utf-8-sig').splitlines()


def archived(uid, path):
    rows = read_export(path)
    if len(rows) > 8192:
        raise ValueError('narrow the time range')
    events, seen = [], set()
    for row in rows:
        stamp, digest, raw = row.split('\t')
        data = sanitize(json.loads(bytes.fromhex(raw)))
        if not data or data['node'] != uid or encode(data)[0] != digest.lower() or millis(data['time']) != int(stamp):
            raise ValueError('invalid archive fact')
        if digest.lower() in seen:
            raise ValueError('duplicate archive fact')
        seen.add(digest.lower())
        events.append((int(stamp), digest.lower(), data))
    return events


def journal(node, path):
    lines = read_export(path)
    if lines[0].strip() != NODES[node][1]:
        raise ValueError('unexpected machine serial')
    split = lines.index('JOURNAL')
    if split < 3 or any(len(line.split()) < 2 for line in lines[2:split]):
        raise ValueError('invalid boot list')
    boots = [line.split()[1] for line in lines[2:split]]
    if (not boots or len(set(boots)) != len(boots) or boots[-1] != UUID(lines[1]).hex or
            any(not re.fullmatch('[a-f0-9]{32}', b) for b in boots)):
        raise ValueError('inconsistent boot list')
    facts = []
    for line in lines[split+1:]:
        row = json.loads(line)
        msg = row['MESSAGE']
        if msg == LISTEN and row.get('_COMM') == 'sshd':
            pass
        elif msg in (MULTI, DOWN) and row.get('_COMM') == 'systemd' and row.get('_PID') == '1':
            pass
        else:
            continue
        wall, age = int(row['__REALTIME_TIMESTAMP']), int(row['__MONOTONIC_TIMESTAMP'])
        if row['_BOOT_ID'] not in boots or wall <= 0 or age < 0:
            raise ValueError('invalid journal entry')
        facts.append((wall//1000, row['_BOOT_ID'], msg, age//1000))
    return boots, sorted(facts)


def proof(action, sent, until, boots, facts):
    """Require one boot since dispatch, a new ID, PID 1's target and sshd in it."""
    window = [(t,b,m,age) for t,b,m,age in facts if sent <= t < until]
    ready = [(t,b,age) for t,b,m,age in window if m == MULTI]
    if len(ready) != 1:
        return
    multi, current, age = ready[0]
    if current not in boots[1:] or multi-age <= sent:
        return
    previous = boots[boots.index(current)-1]
    listening = [(t,b,age) for t,b,m,age in window if m == LISTEN]
    if not listening:
        return
    listen, listen_id, listen_age = listening[0]
    if (listen_id != current or not sent < listen <= multi or listen-listen_age <= sent
            or abs((multi-age)-(listen-listen_age)) > 2000):
        return
    shutting = [(t,b) for t,b,m,_ in window if m == DOWN and t < multi]
    if action == 'soft rebooting':
        if len(shutting) != 1 or shutting[0][1] != previous or shutting[0][0] >= multi-age:
            return
        shutdown = shutting[0][0]
    elif action == 'power on' and not shutting:
        shutdown = None
    else:
        return
    return previous, current, shutdown, listen, multi


def reconcile(events, boots, facts):
    anchors = sorted((t,h) for t,h,row in events if row['power_phase'] == 'accepted')
    for i, (at, digest) in enumerate(anchors):
        rows = group(events, [digest])
        if [row['power_phase'] for row in rows] != ['request','accepted','sent','ack','success']:
            continue
        request, anchor, sent, ack, success = rows
        action = request['power_action']
        stop = min(at+WINDOW, anchors[i+1][0]) if i+1 < len(anchors) else at+WINDOW
        if (not request['request_id'] or request['request_id'] != anchor['request_id']
                or not 0 <= at-millis(request['time']) <= 30000
                or success['power_action'] != action or millis(success['time']) >= stop
                or not sent['request_id'] or sent['request_id'] != ack['request_id']):
            continue
        evidence = proof(action, millis(sent['time']), stop, boots, facts)
        if evidence:
            yield request, anchor, evidence


def statement(anchor, evidence):
    node, key = UUID(anchor['node']).hex, encode(anchor)[0]
    previous, current, down, listen, multi = evidence
    if previous == current or any(not re.fullmatch('[a-f0-9]{32}', b) for b in (previous, current)):
        raise ValueError('invalid boot ID')
    down_value = 'NULL' if down is None else str(int(down))
    return (f"INSERT INTO skyline_ops.power_boot_journal "
            "(node,event_id,previous_boot,current_boot,shutdown_ms,ssh_listen_ms,multi_user_ms)\n"
            f"SELECT p.node,p.event_id,X'{previous}',X'{current}',{down_value},{int(listen)},{int(multi)}\n"
            f"FROM skyline_ops.power_events p WHERE p.node=X'{node}' AND p.event_id=X'{key}' "
            f"AND p.anchor=1 AND p.at_ms={millis(anchor['time'])} "
            "AND JSON_VALUE(p.fact,'$.power_phase')='accepted'\n"
            "AND NOT EXISTS (SELECT 1 FROM skyline_ops.power_boot_journal j "
            "WHERE j.node=p.node AND j.event_id=p.event_id);\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--node', type=int, required=True, choices=sorted(NODES))
    parser.add_argument('--events', required=True, help='local power_events TSV export')
    parser.add_argument('--journal', required=True, help='local historical boot journal export')
    parser.add_argument('--output', required=True, help='new local SQL file for review')
    args = parser.parse_args(argv)
    out = local_path(args.output)
    events = archived(NODES[args.node][0], args.events)
    boots, facts = journal(args.node, args.journal)
    sql = []
    for request, anchor, evidence in reconcile(events, boots, facts):
        sql.append(statement(anchor, evidence))
        print(args.node, request['time'], request['power_action'],
              'to multi-user (ms)', evidence[-1]-millis(request['time']))
    if not sql:
        raise ValueError('no verified operations, no output generated')
    with out.open('x', encoding='ascii') as stream:
        stream.write('START TRANSACTION;\n'+''.join(sql)+'COMMIT;\n')
    print(len(sql), 'verified records. SQL generated locally only.')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        raise SystemExit('Cannot reconcile local files. Check inputs and use a new output path. '
                         f'({type(exc).__name__})') from None
