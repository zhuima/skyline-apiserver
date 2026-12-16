"""Discover stable Redfish nodes in Ironic and refresh only their hardware inventory."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlsplit
from uuid import UUID

sys.path.insert(0, '/root/ironic-redfish-sync')
sys.path.insert(0, str(Path(__file__).resolve().parent))
import redfish_sync as rf
from parts import InventoryError, Reader, check, collect

RUNTIME = Path('/run/skyline-inventory')
STABLE = ('manageable', 'available', 'active')
IN_PROGRESS = ('maintenance', 'reservation', 'retired', 'protected', 'fault',
               'target_power_state', 'target_provision_state')
ARRAYS = ('processors', 'memory_modules', 'drives', 'volumes', 'nics')
INTERVAL = 6 * 3600
RETRY = 15 * 60


def eligible(node):
    # This is not an Ironic inspection. An active node may have an instance.
    return (node.get('driver') == 'redfish' and node.get('provision_state') in STABLE
            and not any(node.get(key) for key in IN_PROGRESS))


def address(node):
    raw = node['driver_info']['redfish_address']
    check(isinstance(raw, str) and raw.isprintable(), 'invalid address')
    parsed = urlsplit(raw if '://' in raw else 'https://' + raw)
    ip = parsed.hostname
    check(parsed.scheme == 'https' and parsed.netloc in (ip, f'{ip}:443')
          and parsed.path in ('', '/') and not parsed.query and not parsed.fragment,
          'expected a BMC HTTPS origin')
    return rf.target_ip({'bmc': ip})


def known_serials():
    # Optional extra identity check for nodes registered by the provisioning sync.
    path = rf.BASE / 'targets.json'
    result = {}
    if path.exists():
        for target in json.loads(rf.secure_file(path)):
            if isinstance(target, dict) and target.get('serial'):
                ip = rf.target_ip(target)
                check(ip not in result, 'duplicate BMC binding')
                result[ip] = rf.clean(target['serial'])
    return result


def due(hw, now, max_age, power_state=None):
    if hw.get('collection_status') == 'waiting_for_power':
        if power_state == 'power on':
            return True
        try:
            age = now - datetime.fromisoformat(hw['last_attempted_at']).timestamp()
        except (KeyError, ValueError, TypeError, OverflowError):
            return True
        return not 0 <= age < min(max_age, INTERVAL)
    if (hw.get('source') != 'Redfish' or not hw.get('detail_for_summary_at')
            or hw.get('detail_for_summary_at') != hw.get('redfish_summary_at')
            or not hw.get('storage_status')
            or not all(isinstance(hw.get(k), list) for k in ARRAYS)):
        return True
    try:
        age = now - datetime.fromisoformat(hw['collected_at']).timestamp()
    except (KeyError, ValueError, TypeError, OverflowError):
        return True
    interval = max_age if hw['storage_status'] == 'complete' else min(max_age, RETRY)
    return not 0 <= age < interval


def snapshot(node, ip, expected):
    old = rf.inventory(node)
    # Reader uses only a root-owned credential for this exact private BMC and
    # verifies its pinned certificate or CA. Never send Ironic credentials to it.
    reader = Reader(ip)
    try:
        location = node['driver_info'].get('redfish_system_id')
        if not location:
            systems = reader('/redfish/v1/Systems')
            check(len(systems['Members']) == systems.get('Members@odata.count', 1) == 1
                  and not systems.get('Members@odata.nextLink') and not systems.get('@odata.nextLink'),
                  'ambiguous system')
            location = systems['Members'][0]['@odata.id']
        check(re.fullmatch(r'/redfish/v1/Systems/[a-zA-Z0-9_.-]+', location), 'invalid system')
        system = reader(location)
        serial = rf.clean(system['SerialNumber'])
        hwid = UUID(system['UUID'])
        props = node.get('properties') or {}
        check(serial and all(not value or rf.clean(value).casefold() == serial.casefold()
                             for value in (expected, old.get('serial_number'),
                                           props.get('serial'), props.get('serial_number'))),
              'serial mismatch')
        check(hwid.int not in (0, (1 << 128)-1) and
              (not old.get('system_uuid') or UUID(old['system_uuid']) == hwid),
              'hardware UUID mismatch')
        cpu = system.get('ProcessorSummary') or {}
        memory = (system.get('MemorySummary') or {}).get('TotalSystemMemoryGiB')
        stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
        if not (cpu.get('Count') and memory):
            # Some BMCs retain parts while off, others report zero CPU/RAM.
            # Do not mark the previous snapshot as freshly collected.
            check(system.get('PowerState') == 'Off', 'missing CPU or memory')
            return {'collection_status': 'waiting_for_power', 'last_attempted_at': stamp,
                    'serial_number': serial, 'system_uuid': str(hwid)}
        check(cpu['Count'] > 0 and memory > 0, 'invalid CPU or memory')
        parts = collect(reader, location, serial, str(hwid))
    finally:
        reader.conn.close()
    # Chassis-only storage is not a successful RAID scan. Keep the last known
    # disks separately, never combine OS block devices with physical drive counts.
    if parts['storage_status'] == 'controller_unavailable' and (
            old.get('storage_status') != 'controller_unavailable'
            and (old.get('drives') or old.get('volumes'))):
        parts['previous_storage'] = {k: old.get(k) for k in
                                     ('source', 'collected_at', 'drives', 'volumes')}
    parts.update(serial_number=serial, serial_source='Redfish ComputerSystem',
                 system_uuid=str(hwid), cpu_count=cpu['Count'], memory_gib=memory,
                 redfish_summary_at=stamp, detail_for_summary_at=stamp,
                 collection_status='complete' if parts['storage_status'] == 'complete' else 'partial',
                 last_attempted_at=stamp)
    for k, v in [('manufacturer', system.get('Manufacturer')), ('model', system.get('Model')),
                 ('bios_version', system.get('BiosVersion')), ('cpu_model', cpu.get('Model'))]:
        if rf.clean(v):
            parts[k] = rf.clean(v)
    return parts


def unchanged(before, now):
    return (eligible(now) and all(now.get(k) == before.get(k) for k in
            ('uuid', 'name', 'driver_info', 'instance_uuid', 'provision_state', 'power_state',
             'provision_updated_at', 'inspection_finished_at', 'properties'))
            and rf.inventory(now) == rf.inventory(before))


def write_verified(api, node, parts):
    path = '/nodes/' + str(UUID(node['uuid']))
    current = api.call('GET', path)
    check(unchanged(node, current), 'node changed during collection')
    old = rf.inventory(current)
    root = '/extra/hardware_inventory'
    if 'hardware_inventory' not in (current.get('extra') or {}):
        patch = [{'op': 'add', 'path': root, 'value': parts}]
    else:
        patch = [{'op': 'add', 'path': root + '/' + key, 'value': val}
                 for key, val in parts.items() if old.get(key) != val]
    if patch:
        api.call('PATCH', path, patch)
    after = api.call('GET', path + '?fields=extra')
    check(rf.inventory(after) == {**old, **parts}, 'inventory read-back failed')


def run(api, apply=False, max_age=INTERVAL, runtime=None):
    nodes, bindings = api.nodes(), known_serials()
    now = time.time()
    addresses, owners, pending = {}, {}, {}
    counts = Counter()

    def report(uid, outcome, **info):
        counts[outcome] += 1
        print(json.dumps(dict(node=uid, outcome=outcome, **info)), flush=True)

    def failed(uid, exc):
        if runtime:
            (runtime / uid).touch()
        # Exception messages may contain authentication or device data.
        report(uid, 'failed', reason=str(exc) if isinstance(exc, InventoryError) else type(exc).__name__)

    def identities(hw):
        return {(field, str(hw[field]).casefold()) for field in ('serial_number', 'system_uuid')
                if hw.get(field)}

    for node in nodes:
        uid = str(UUID(node['uuid']))
        for key in identities(rf.inventory(node)):
            owners.setdefault(key, set()).add(uid)
        if node.get('driver') == 'redfish':
            try:
                addresses[uid] = address(node)
            except (KeyError, TypeError, ValueError, rf.Error):
                report(uid, 'skipped', reason='invalid or excluded address')
    usage = Counter(addresses.values())
    with ThreadPoolExecutor(max_workers=3) as pool:
        for node in nodes:
            uid = str(UUID(node['uuid']))
            if not eligible(node) or uid not in addresses:
                continue
            ip = addresses[uid]
            if usage[ip] != 1:
                report(uid, 'skipped', reason='ambiguous BMC binding')
                continue
            if not due(rf.inventory(node), now, max_age, node.get('power_state')):
                continue
            if runtime and max_age and (runtime / uid).exists() and (
                    now - (runtime / uid).stat().st_mtime < RETRY):
                continue
            try:
                rf.credentials(ip)
            except (OSError, ValueError, rf.Error):
                report(uid, 'skipped', reason='missing or invalid trusted BMC credentials')
                continue
            pending[pool.submit(snapshot, node, ip, bindings.get(ip))] = node

        # Validate identities for the whole batch before committing any results.
        results = []
        for future in as_completed(pending):
            node = pending[future]
            uid = node['uuid']
            try:
                data = future.result()
                for key in identities(data):
                    owners.setdefault(key, set()).add(uid)
                results.append((node, data))
            except Exception as exc:
                failed(uid, exc)

    for node, data in results:
        uid = node['uuid']
        try:
            check(all(owners[key] == {uid} for key in identities(data)), 'ambiguous identity')
            if apply:
                write_verified(api, node, data)
                if runtime:
                    (runtime / uid).unlink(missing_ok=True)
            if data.get('collection_status') == 'waiting_for_power':
                report(uid, 'waiting_for_power')
            else:
                report(uid, 'verified' if apply else 'preview', storage=data['storage_status'],
                       **{k: len(data[k]) for k in ARRAYS})
        except Exception as exc:
            failed(uid, exc)
    if counts:
        print(json.dumps(dict(summary=counts)), flush=True)
    return int(bool(counts['failed']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='save snapshots in Ironic')
    parser.add_argument('--force', action='store_true', help='ignore age and retry delay only')
    args = parser.parse_args()
    check(os.geteuid() == 0, 'run as root')
    os.umask(0o077)
    RUNTIME.mkdir(exist_ok=True, mode=0o700)
    with (RUNTIME / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return run(rf.Ironic(), args.apply, 0 if args.force else INTERVAL,
                   RUNTIME if args.apply else None)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        print('Inventory refresh failed:', type(exc).__name__, file=sys.stderr)
        sys.exit(1)
