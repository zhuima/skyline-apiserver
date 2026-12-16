"""Skyline detail refresh for one approved chassis after a new successful inspection."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
from uuid import UUID

sys.path.insert(0, '/root/ironic-redfish-sync')
sys.path.insert(0, str(Path(__file__).resolve().parent))
import redfish_sync as rf
from parts import Reader, check, collect

FIELDS = ('uuid,name,driver,inspect_interface,inspection_finished_at,provision_state,'
          'maintenance,target_power_state,target_provision_state,reservation,retired,'
          'protected,instance_uuid,last_error,extra')
ARRAYS = ('processors', 'memory_modules', 'drives', 'volumes', 'nics')


def ready(node, target, hw_uuid):
    hw = rf.inventory(node)
    return (node['name'] == target['name'] and node['driver'] == 'redfish'
            and node['inspect_interface'] == 'redfish-summary'
            and node['provision_state'] == 'manageable' and node['inspection_finished_at']
            and not any(node.get(k) for k in ('maintenance', 'reservation', 'retired', 'protected',
                            'instance_uuid', 'last_error', 'target_power_state', 'target_provision_state'))
            and hw.get('serial_number') == target['serial'] and hw.get('system_uuid') == hw_uuid
            and hw.get('source') == 'Redfish' and hw.get('redfish_summary_at')
            and hw.get('detail_for_summary_at') != hw['redfish_summary_at'])


def refresh(api, target, hw_uuid, attempts=None):
    ip = rf.target_ip(target)
    check(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,80}', target['name']), 'invalid name')
    try:
        initial = api.call('GET', '/nodes/' + target['name'] + '?fields=' + FIELDS)
    except rf.Error as exc:
        if str(exc).startswith('Ironic GET HTTP 404 '):
            return
        raise
    if not ready(initial, target, hw_uuid):
        return
    hw = rf.inventory(initial)
    uid = str(UUID(initial['uuid']))
    suffix = '/nodes/' + uid
    def verify():
        n = api.call('GET', suffix)
        info = n['driver_info']
        check(ready(n, target, hw_uuid) and n['uuid'] == uid
              and n['inspection_finished_at'] == initial['inspection_finished_at']
              and rf.inventory(n) == hw and info.get('redfish_address') in (ip, 'https://' + ip),
              'identity, summary or state changed')
        return info.get('redfish_system_id')
    registered = verify()
    location = registered
    # Limit retries per completed summary. A new inspection re-arms collection.
    if attempts:
        stamp = hashlib.sha256((uid + hw['redfish_summary_at']).encode()).hexdigest()
        count = attempts.read_text().splitlines().count(stamp) if attempts.is_file() else 0
        if count >= 3:
            return
        attempts.write_text((stamp + '\n') * (count + 1))
    reader = Reader(ip)
    try:
        if not location:
            systems = reader('/redfish/v1/Systems')
            check(len(systems['Members']) == 1, 'ambiguous system')
            location = systems['Members'][0]['@odata.id']
        check(re.fullmatch(r'/redfish/v1/Systems/[a-zA-Z0-9_.-]+', location), 'invalid system')
        parts = collect(reader, location, target['serial'], hw_uuid)
    finally:
        reader.conn.close()
    check(len(parts['processors']) == hw['cpu_count'] and
          sum(d['size_mib'] for d in parts['memory_modules']) == hw['memory_gib'] * 1024,
          'stale inspection totals')
    check(verify() == registered, 'system resource changed')
    parts['detail_for_summary_at'] = hw['redfish_summary_at']
    patch = [{'op': 'add', 'path': '/extra/hardware_inventory/' + k, 'value': v}
             for k, v in parts.items() if k in ARRAYS + ('collected_at','detail_for_summary_at')]
    api.call('PATCH', suffix, patch)
    after = rf.inventory(api.call('GET', suffix + '?fields=extra'))
    check(after == {**hw, **parts}, 'failed to verify inventory')
    print(target['name'], 'verified parts', {k: len(after[k]) for k in ARRAYS})


if __name__ == '__main__':
    args = argparse.ArgumentParser()
    args.add_argument('name')
    args.add_argument('serial')
    args.add_argument('hardware_uuid', type=UUID)
    opts = args.parse_args()
    try:
        targets = json.loads(rf.secure_file(rf.BASE / 'targets.json'))
        matches = [t for t in targets if t.get('name') == opts.name and t.get('serial') == opts.serial]
        check(len(matches) == 1, 'target not approved')
        refresh(rf.Ironic(), matches[0], str(opts.hardware_uuid), Path('/run/skyline-inventory/attempts'))
    except Exception as exc:
        # Keep credentials, Redfish payloads and Ironic responses out of the journal.
        print('Hardware detail refresh failed:', type(exc).__name__, file=sys.stderr)
        sys.exit(1)
