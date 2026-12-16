"""Controller-only, one approved deployment per check. No credential discovery."""
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

FEED = Path('/run/ironic-events/events.json')
REPORTS = Path('/var/lib/skyline-delivery')
TARGETS = {
    '10000000-0000-4000-8000-000000000002': ('192.0.2.12', 'DEMO00002'),
    '10000000-0000-4000-8000-000000000003': ('192.0.2.13', 'DEMO00003'),
    '10000000-0000-4000-8000-000000000004': ('192.0.2.14', 'DEMO00004'),
}
STEPS = ('init-local', 'init', 'modules:config', 'modules:final', 'finished')


def epoch(stamp):
    value = dt.datetime.fromisoformat(stamp)
    if value.tzinfo is None:
        raise ValueError()
    return value.timestamp()


def current(uid, stamp, now):
    snapshot = json.loads(FEED.read_bytes())
    if not (0 <= now - epoch(snapshot['generated_at']) <= 30
            and 0 <= now - epoch(stamp) <= 1800):
        return False
    # The collector publishes newest first. Decline ambiguous or superseded jobs.
    moves = [e for e in snapshot['events'] if e.get('node') == uid
             and e.get('source') == 'Ironic' and ' → ' in e.get('detail', '')]
    return bool(moves and moves[0]['time'] == stamp
                and moves[0]['detail'] == 'deploying → active'
                and all(epoch(m['time']) < epoch(stamp) for m in moves[1:]))


def observe(ip, account, creds):
    if account != 'skyline-check':
        raise ValueError()
    hosts = creds / 'known_hosts'
    pin = hosts.read_text('ascii').strip()
    if not re.fullmatch(re.escape(ip) + r' ssh-ed25519 [A-Za-z0-9+/=]{64,100}', pin):
        raise ValueError()
    identity = creds / 'identity'
    if not identity.is_file() or identity.stat().st_mode & 0o077:
        raise ValueError()
    command = ['/usr/bin/ssh', '-4', '-v', '-F', '/dev/null', '-T',
               '-i', str(identity), '-oBatchMode=yes', '-oIdentitiesOnly=yes',
               '-oIdentityAgent=none', '-oForwardAgent=no', '-oClearAllForwardings=yes',
               '-oPreferredAuthentications=publickey', '-oPasswordAuthentication=no',
               '-oKbdInteractiveAuthentication=no', '-oStrictHostKeyChecking=yes',
               '-oUserKnownHostsFile=' + str(hosts), '-oGlobalKnownHostsFile=/dev/null',
               '-oUpdateHostKeys=no', '-oHostKeyAlgorithms=ssh-ed25519',
               '-oConnectionAttempts=1', '-oConnectTimeout=6',
               account + '@' + ip, '/usr/bin/cat /var/lib/skyline-acceptance/first-boot.json']
    # Do not log SSH diagnostics, command output or arbitrary strings from the OS.
    # The unit caps file sizes and lifetime. Require actual public-key authentication.
    with tempfile.TemporaryFile() as output, tempfile.NamedTemporaryFile() as debug:
        # Keep the local SSH client's authentication result separate from the
        # remote program's stderr. The client closes unrelated inherited fds.
        command[1:1] = ['-E', debug.name]
        subprocess.run(command, stdin=subprocess.DEVNULL, check=True, timeout=20,
                       stdout=output, stderr=subprocess.DEVNULL, env={'LC_ALL':'C', 'PATH':'/usr/bin:/bin'})
        debug.seek(0)
        if not re.search(rb'(?m)^(?:Authenticated to [^\n]+ using "publickey"\.|'
                         rb'debug1: Authentication succeeded \(publickey\)\.)$', debug.read().replace(b'\r\n', b'\n')):
            raise ValueError()
        output.seek(0)
        raw = output.read(2049)
        if len(raw) > 2048:
            raise ValueError()
        return json.loads(raw)


def verify(uid, creds):
    ip, serial = TARGETS[uid]
    config = json.loads((creds / 'approval.json').read_bytes())
    if set(config) != {'username', 'deployment_time'}:
        return 'unapproved'
    stamp = config['deployment_time']
    if not current(uid, stamp, time.time()):
        return 'no matching deployment'
    path = REPORTS / (uid + '.json')
    if path.exists() and json.loads(path.read_bytes()).get('deployment_time') == stamp:
        return 'already verified'
    facts = observe(ip, config['username'], creds)
    now = time.time()
    if facts['serial'] != serial or not current(uid, stamp, now):
        return 'identity or deployment mismatch'
    deployed, verified = int(epoch(stamp)), int(now)
    times = {key:facts['times'][key] for key in STEPS}
    values = [deployed, *times.values(), verified]
    if (any(type(x) is not int for x in values) or values != sorted(values)
            or facts.get('first_boot') is not True or facts.get('cloud_init') != 'done'
            or facts.get('datasource') != 'configdrive'):
        return 'incomplete first boot'
    data = dict(uuid=uid, source='controller', serial_match=True, deployed=deployed,
                deployment_time=stamp, verified=verified, times=times)
    with tempfile.NamedTemporaryFile(dir=REPORTS, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(json.dumps(data).encode('ascii'))
            out.flush()
            os.fchmod(out.fileno(), 0o640)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    return 'verified'


if __name__ == '__main__':
    try:
        result = verify(sys.argv[1], Path(os.environ['CREDENTIALS_DIRECTORY']))
    except (OSError, KeyError, ValueError, IndexError, TypeError, AttributeError,
            OverflowError, RecursionError, subprocess.SubprocessError):
        result = 'missing authorization or failed read-only check'
    print('Delivery verification:', result)
    sys.exit(0 if result in ('verified', 'already verified') else 1)
