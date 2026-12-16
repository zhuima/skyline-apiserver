"""Run locally after cloud-final. Only the acceptance group may read the receipt."""
import email.utils
import grp
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path


def export():
    status = json.loads(subprocess.check_output(
        ['/usr/bin/cloud-init', 'status', '--wait', '--format', 'json'], timeout=90))
    if status.get('status') != 'done' or status.get('errors') or status.get('recoverable_errors'):
        raise ValueError('cloud-init was not clean')
    if subprocess.check_output(['/usr/bin/cloud-id'], text=True, timeout=10).strip() != 'configdrive':
        raise ValueError('unexpected datasource')
    times = {}
    boots = 0
    with Path('/var/log/cloud-init-output.log').open(errors='replace') as source:
        for line in source:
            m = re.search(r"Cloud-init v\.\s+\S+ (?:running '([^']+)'|finished) at (.+? [+-]\d{4})\.", line)
            if not m:
                continue
            step = m[1] or 'finished'
            if step == 'init-local':
                boots += 1
                times.clear()
            if step in ('init-local', 'init', 'modules:config', 'modules:final', 'finished'):
                times[step] = int(email.utils.parsedate_to_datetime(m[2]).timestamp())
    if 'finished' not in times or 'init-local' not in times:
        raise ValueError('missing boot records')
    return {'serial': Path('/sys/class/dmi/id/product_serial').read_text().strip(),
            'times': times, 'first_boot': boots == 1,
            'cloud_init': 'done', 'datasource': 'configdrive'}


def publish():
    facts = export()
    if not facts['first_boot'] or len(facts['times']) != 5:
        raise ValueError('incomplete or ambiguous first boot')
    root = Path('/var/lib/skyline-acceptance')
    gid = grp.getgrnam('skyline-accept').gr_gid
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink() or root.stat().st_uid != 0 or root.stat().st_mode & 0o022:
        raise ValueError('unsafe receipt directory')
    os.chown(root, 0, gid)
    os.chmod(root, 0o750)
    with tempfile.NamedTemporaryFile(dir=root) as tmp:
        tmp.write(json.dumps(facts).encode('ascii'))
        tmp.flush()
        os.fchown(tmp.fileno(), 0, gid)
        os.fchmod(tmp.fileno(), 0o640)
        os.link(tmp.name, root / 'first-boot.json')


if __name__ == '__main__':
    publish()
