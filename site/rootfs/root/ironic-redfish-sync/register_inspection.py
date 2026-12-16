#!/opt/stack/bifrost/bin/python
"""Enable a local Redfish hardware subclass on the verified Ironic version.
Keep the upstream Redfish hardware type name, add a separate inspection interface.
"""
from pathlib import Path
from importlib.metadata import distribution
import os
import shutil
import stat
import tempfile

base = Path('/root/ironic-redfish-sync/backup')
pkg = distribution('ironic')
if pkg.version != '35.2.1.dev22':
    raise SystemExit('Revalidate against this release before applying the registration overlay')
entry = next(Path(pkg.locate_file(f)) for f in pkg.files if str(f).endswith('.dist-info/entry_points.txt') and 'ironic-' in str(f))
conf = Path('/etc/ironic/ironic.conf')
ops = [(entry, 'redfish = ironic.drivers.redfish:RedfishHardware',
        'redfish = site_redfish_inspection:SiteRedfishHardware'),
       (conf, 'enabled_inspect_interfaces = no-inspect,agent',
        'enabled_inspect_interfaces = no-inspect,agent,redfish-summary')]
os.umask(0o077)
base.mkdir(parents=True, mode=0o700, exist_ok=True)
plan = []
for path, before, after in ops:
    original = path.read_text()
    if after in original.splitlines():
        continue
    if original.splitlines().count(before) != 1:
        raise SystemExit('Unrecognized file, check ' + str(path))
    backup = base / path.name
    if not backup.exists():
        shutil.copy2(path,backup)
        os.chown(backup, path.stat().st_uid, path.stat().st_gid)
    plan.append((path, original.replace(before+'\n',after+'\n')))
for path, contents in plan:
    mode = path.stat()
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False) as t:
        t.write(contents)
        os.fchown(t.fileno(), mode.st_uid, mode.st_gid)
        os.fchmod(t.fileno(), stat.S_IMODE(mode.st_mode))
    os.replace(t.name, path)
    print('Registered interface in',path)
