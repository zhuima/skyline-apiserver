"""Read-only SSH availability for fixed enrolled nodes with a new start operation.

Never supplies a login or a key. The server host key is compared to the one
verified over the existing authenticated management connection. A network
transition by itself is never written to the verified operating system table.
"""
import base64
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import time
from uuid import UUID

H = runpy.run_path(str(Path(__file__).with_name('site_power_history.py')))
TARGETS = {
    '10000000-0000-4000-8000-000000000002': ('192.0.2.12','wFnpYQBnq0PbtFzXW7xTdtwEM9T7pwl+ftk+H/2VM0E'),
    '10000000-0000-4000-8000-000000000003': ('192.0.2.13','Dr23+AfWsdjrAFFw5Gg7Sm5lsZ2yHwxXcNiCFEUTpEM'),
    '10000000-0000-4000-8000-000000000004': ('192.0.2.14','NLna46h1BSjj9/uxplJAy5ep3DFosyXatd1VBPnhk5s'),
}
DB = ['/usr/bin/mariadb','--no-defaults','--protocol=socket','--socket=/run/mysqld/mysqld.sock',
      '--connect-timeout=2','--user=skyline-watch','--batch','--raw','--skip-column-names',
      '--database=skyline_ops']


def now():
    return time.time_ns()//1000000


def query(sql):
    result = subprocess.run(DB, input=sql.encode('ascii'), stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, check=True, timeout=4)
    return result.stdout.decode('ascii').splitlines()


def check_service(uid):
    # The only targets are the previously verified IPs above, on their
    # documented SSH service. No credential, user authentication or command.
    ip, expected = TARGETS[uid]
    try:
        proc = subprocess.run(['/usr/bin/ssh-keyscan','-4','-T','2','-t','ed25519',ip],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=4)
    except subprocess.TimeoutExpired:
        return 'unreachable'
    if proc.returncode not in (0,1):
        return 'unknown'
    if not proc.stdout:
        return 'unreachable'
    parts = proc.stdout.split()
    if len(parts) != 3 or parts[:2] != [ip.encode(), b'ssh-ed25519']:
        return 'unknown'
    key = hashlib.sha256(base64.b64decode(parts[2], validate=True)).digest()
    fingerprint = base64.b64encode(key).decode().rstrip('=')
    return 'reachable' if fingerprint == expected else 'mismatch'


def tasks(doc, current):
    """The newest accepted operation supersedes previous observations.
    A denied concurrent request alone cannot displace an accepted operation.
    """
    if not 0 <= current-H['millis'](doc['generated_at']) <= 30000:
        return {}
    result = {}
    for uid in TARGETS:
        facts = []
        for raw in doc['events']:
            if raw.get('node') != uid:
                continue
            row = H['sanitize'](raw)
            if row:
                facts.append((H['millis'](row['time']), H['encode'](row)[0], row))
        last = max((x for x in facts if x[2]['power_phase']=='accepted'), default=None)
        if not last or not 0 <= current-last[0] <= H['BOOT_WINDOW']:
            continue
        rows = H['group'](facts, [last[1]])
        if (not rows or rows[0]['power_phase'] != 'request' or
                rows[0]['power_action'] not in H['STARTS_OS'] or
                any(r['power_phase']=='failed' for r in rows)):
            continue
        sent = [r for r in rows if r['power_phase'] in ('sent','ack','success')]
        if not sent:
            continue
        limit = H['millis'](rows[0]['time']) + H['BOOT_WINDOW']
        if current < limit:
            result[uid] = (last[1],limit)
    return result


class Observation:
    def __init__(self, uid, event_id):
        self.uid, self.eid = uid, bytes.fromhex(event_id).hex()
        self.node = UUID(uid).hex
        rows = query("SELECT phase,at_ms FROM power_ssh_observations "
                     f"WHERE node=X'{self.node}' AND event_id=X'{self.eid}';")
        existing = dict(row.split('\t') for row in rows)
        self.down = int(existing.get('unavailable', 0))
        self.done = 'observed' in existing
        self.first = self.online = 0

    def record(self, phase, stamp):
        assert phase in ('unavailable', 'observed')
        query('INSERT IGNORE INTO power_ssh_observations (node,event_id,phase,at_ms) '
              f"VALUES (X'{self.node}',X'{self.eid}','{phase}',{int(stamp)});")
        print('SSH observation',TARGETS[self.uid][0],phase,int(stamp),flush=True)

    def update(self, result, stamp):
        if self.done:
            return
        if result == 'mismatch':
            # Reinstall / IP reassignment needs new independent host verification.
            self.done = True
            print('Host identity needs verification',TARGETS[self.uid][0],flush=True)
        elif result == 'unreachable':
            self.online = 0
            if not self.down:
                if self.first and stamp-self.first >= 3000:
                    self.record('unavailable', self.first)
                    self.down = self.first
                else:
                    self.first = stamp
        elif result == 'reachable':
            self.first = 0
            if self.down and stamp > self.down:
                if self.online and stamp-self.online >= 3000:
                    self.record('observed', self.online)
                    self.done = True
                else:
                    self.online = stamp
        else:
            self.first = self.online = 0


def feed():
    with H['FEED'].open('rb') as stream:
        return tasks(json.loads(stream.read(4*1024*1024)), now())


def run():
    watches = {}
    last_error = None
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        while True:
            try:
                active = feed()
                watches = {uid: w for uid,w in watches.items()
                           if uid in active and w.eid == active[uid][0]}
                pending = {}
                for uid, (key,_) in active.items():
                    if uid not in watches:
                        watches[uid] = Observation(uid,key)
                    if not watches[uid].done:
                        pending[uid] = pool.submit(check_service,uid)
                results = {uid: (future.result(), now()) for uid,future in pending.items()}
                if results:
                    current = feed()
                    for uid, (result,stamp) in results.items():
                        if active[uid] == current.get(uid):
                            watches[uid].update(result,stamp)
                last_error = None
                time.sleep(5 if pending else 2)
            except (OSError,ValueError,TypeError,KeyError,AttributeError,subprocess.SubprocessError) as exc:
                if type(exc).__name__ != last_error:
                    last_error = type(exc).__name__
                    print('SSH observer unavailable:',last_error,flush=True)
                time.sleep(3)


if __name__ == '__main__':
    if sys.argv[1:] == ['--check']:
        print('current boot tasks:',len(feed()))
        print('database:',query('SELECT COUNT(*) FROM power_ssh_observations;'))
        for uid in TARGETS:
            print(TARGETS[uid][0], check_service(uid))
    elif not sys.argv[1:]:
        run()
