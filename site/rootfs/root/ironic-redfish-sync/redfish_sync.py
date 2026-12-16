#!/opt/stack/bifrost/bin/python
"""Discover approved Redfish targets and enroll them in standalone Ironic."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl
import stat
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit, unquote
from uuid import UUID

import requests
import urllib3
import yaml

BASE = Path('/etc/ironic-redfish-sync')
CLOUDS = Path('/root/.config/openstack/clouds.yaml')
CONTROL = {'198.51.100.11', '192.0.2.11', '203.0.113.2'}
OWNER = 'redfish-sync-v1'


class Error(Exception):
    """Only non-sensitive messages are shown to operators."""


def require(condition, message):
    if not condition:
        raise Error(message)


def clean(value):
    text = value.strip() if isinstance(value, str) else ''
    if text.lower() in ('0', 'none', 'n/a', 'null', 'unknown', 'not specified',
                        'default string', 'to be filled by o.e.m.'):
        return ''
    require(not text or (len(text) <= 255 and text.isprintable()), 'invalid text')
    return text


def secure_file(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077,
            'file must be root-only, regular and not a symlink')
    return path.read_text(encoding='utf-8')


def target_ip(target):
    require(isinstance(target, dict) and set(target) <= {'bmc', 'name', 'serial'},
            'specify bmc and optional name and serial only')
    ip = ipaddress.IPv4Address(target['bmc'])
    require(str(ip) == target['bmc'] and ip.is_private and not ip.is_loopback
            and not ip.is_link_local and not ip.is_multicast and not ip.is_reserved
            and not ip.is_unspecified and str(ip) not in CONTROL, 'excluded address')
    require('name' not in target or bool(clean(target['name'])), 'empty name')
    require('serial' not in target or bool(clean(target['serial'])), 'empty serial')
    return str(ip)


def safe_path(link, host):
    """Follow relative or same-authority HTTPS resources only."""
    require(isinstance(link, str), 'missing Redfish link')
    u = urlsplit(link)
    require(not u.fragment and not u.username and not u.password and
            ((not u.scheme and not u.netloc) or
             (u.scheme == 'https' and u.hostname == host and u.port in (None, 443))),
            'foreign Redfish link')
    decoded = unquote(u.path)
    require(decoded.startswith('/redfish/v1/') and '\\' not in decoded
            and not set(decoded.split('/')) & {'..', '.'}, 'invalid Redfish path')
    return u.path + ('?' + u.query if u.query else '')


def discover(target, get):
    ip = target_ip(target)
    root = get('/redfish/v1/')
    link = (root.get('Systems') or {}).get('@odata.id')
    systems, pages = [], set()
    require(link, 'no Systems collection')
    while link:
        path = safe_path(link, ip)
        require(path not in pages and len(pages) < 16, 'invalid Systems pagination')
        pages.add(path)
        res = get(path)
        systems.extend(safe_path(m.get('@odata.id'), ip) for m in res['Members'])
        require(len(systems) <= 128, 'too many Systems members')
        link = res.get('Members@odata.nextLink') or res.get('@odata.nextLink')
    expected = clean(target.get('serial'))
    require(len(systems) == 1 or expected, 'no unique system, provide serial')
    matches = []
    for path in systems:
        require('?' not in path, 'invalid system identifier')
        system = get(path)
        serial = clean(system.get('SerialNumber'))
        if serial and (not expected or serial.casefold() == expected.casefold()):
            matches.append((path, system, serial))
    require(len(matches) == 1, 'missing, ambiguous or mismatched serial')
    path, system, serial = matches[0]
    require(serial.upper() != 'DEMO00001', 'controller serial excluded')
    default = 'bm-' + re.sub('[^a-z0-9-]+', '-', serial.lower()).strip('-')
    name = clean(target.get('name')) or default
    require(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,253}[a-zA-Z0-9]', name)
            and name.lower() not in ('examplelab-91001', 'ubuntu'), 'invalid or protected node name')
    cpu = system.get('ProcessorSummary') or {}
    fields = {
        'serial_number': serial, 'manufacturer': clean(system.get('Manufacturer')),
        'model': clean(system.get('Model')), 'bios_version': clean(system.get('BiosVersion')),
        'cpu_model': clean(cpu.get('Model')), 'cpu_count': cpu.get('Count'),
        'memory_gib': (system.get('MemorySummary') or {}).get('TotalSystemMemoryGiB')
    }
    for key in ('cpu_count', 'memory_gib'):
        if not isinstance(fields[key], (int, float)) or fields[key] <= 0:
            fields.pop(key)
    if system.get('UUID'):
        try:
            sid = UUID(system['UUID'])
            if sid.int not in (0, (1 << 128)-1):
                fields['system_uuid'] = str(sid)
        except (ValueError, TypeError, AttributeError):
            pass
    return {'bmc': ip, 'serial': serial, 'system_id': path, 'name': name,
            'explicit_name': bool(target.get('name')),
            'inventory': {k: v for k, v in fields.items() if v}}


def inventory(node):
    return (node.get('extra') or {}).get('hardware_inventory') or {}


def changes(record, node):
    """Never replace credentials, original timestamps, NICs, disks or other extra fields."""
    patch = []
    if node['driver_info'].get('redfish_system_id') != record['system_id']:
        patch.append({'op': 'add', 'path': '/driver_info/redfish_system_id',
                      'value': record['system_id']})
    old = inventory(node)
    for k, v in record['inventory'].items():
        if old.get(k) != v:
            patch.append({'op': 'add', 'path': '/extra/hardware_inventory/' + k, 'value': v})
    return patch


def plan(record, nodes):
    matches = []
    hwid = record['inventory'].get('system_uuid')
    for node in nodes:
        info = node.get('driver_info') or {}
        ip = urlsplit(info.get('redfish_address') or '').hostname or info.get('ipmi_address')
        old = inventory(node)
        sn = clean(old.get('serial_number') or (node.get('properties') or {}).get('serial'))
        same_serial = sn.casefold() == record['serial'].casefold()
        same_name = (node.get('name') or '').lower() == record['name'].lower()
        same_ip = ip == record['bmc']
        same_hw = hwid and hwid == old.get('system_uuid')
        if not (same_name or same_ip or same_serial or same_hw):
            continue
        require(same_ip and same_serial and (same_name or not record.get('explicit_name', True))
                and old.get('serial_number') and (not hwid or not old.get('system_uuid') or same_hw),
                'name, BMC, serial or hardware UUID conflict; no changes')
        matches.append(node)
    require(len(matches) <= 1, 'multiple Ironic identities')
    if not matches:
        return 'create', None
    node = matches[0]
    if (node.get('driver') != 'redfish' or node.get('provision_state') not in ('enroll', 'manageable')
            or any(node.get(k) for k in ('maintenance', 'reservation', 'target_power_state',
                                         'target_provision_state', 'instance_uuid', 'retired',
                                         'protected', 'fault'))):
        return 'skip', node
    if changes(record, node):
        return 'update', node
    return 'unchanged', node


def credentials(ip, supplied=None):
    c = supplied if supplied is not None else json.loads(secure_file(BASE / 'credentials' / (ip + '.json')))
    require(isinstance(c, dict), 'invalid credential object')
    require(all(isinstance(c.get(k), str) and c[k] for k in ('username', 'password')),
            'missing BMC credentials')
    require(':' not in c['username'], 'invalid BMC user')
    fp = c.get('fingerprint_sha256')
    if fp:
        require(re.fullmatch('[0-9a-fA-F]{64}', fp.replace(':', '')), 'invalid certificate pin')
    ca = c.get('ironic_verify_ca', True)
    require(isinstance(ca, bool) or (isinstance(ca, str) and ca.startswith('/') and Path(ca).is_file()),
            'expect true, false or a CA file')
    require(ca is not False or fp, 'self-signed certificate requires a fingerprint')
    return c


def fetch(target, c):
    ip = target_ip(target)
    ca = c.get('ironic_verify_ca', True)
    pin = c.get('fingerprint_sha256')
    # urllib3 checks a configured SHA-256 pin during TLS setup before sending credentials.
    client = urllib3.HTTPSConnectionPool(
        ip, port=443, timeout=urllib3.Timeout(connect=5, read=15), retries=False,
        assert_fingerprint=pin, cert_reqs=ssl.CERT_NONE if pin else ssl.CERT_REQUIRED,
        ca_certs=ca if isinstance(ca, str) else None)
    headers = urllib3.make_headers(basic_auth=c['username'] + ':' + c['password'])
    headers['Accept'] = 'application/json'

    def get(path):
        response = client.request('GET', safe_path(path, ip), headers=headers, redirect=False)
        require(response.status == 200, 'Redfish GET HTTP ' + str(response.status))
        return json.loads(response.data)
    try:
        return discover(target, get)
    finally:
        client.close()


class Ironic:
    def __init__(self):
        cfg = yaml.safe_load(secure_file(CLOUDS))['clouds']['bifrost']
        auth = cfg['auth']
        endpoint = auth['endpoint'].rstrip('/')
        require(cfg.get('auth_type') == 'http_basic' and endpoint in
                ('http://203.0.113.2:6385', 'http://127.0.0.1:6385', 'http://192.0.2.11:6385'),
                'unexpected Bifrost endpoint')
        self.url = endpoint + '/v1'
        self.client = requests.Session()
        self.client.trust_env = False
        self.client.auth = (auth['username'], auth['password'])
        self.client.headers['X-OpenStack-Ironic-API-Version'] = '1.81'

    def call(self, method, path, body=None):
        require((method == 'GET' and (path.startswith('/nodes') or path == '/drivers/redfish')) or
                (method == 'POST' and path == '/nodes') or
                (method == 'PATCH' and re.fullmatch(r'/nodes/[a-f0-9-]{36}', path)
                 and all(item['op'] == 'add' and (item['path'].startswith('/extra/hardware_inventory/')
                         or (item['path'] == '/extra/hardware_inventory'
                             and isinstance(item['value'], dict))
                         or item['path'] == '/driver_info/redfish_system_id') for item in body)) or
                (method == 'PUT' and re.fullmatch(r'/nodes/[a-f0-9-]{36}/states/provision', path)
                 and body == {'target': 'manage'}), 'unsupported Ironic operation')
        resp = self.client.request(method, self.url + path, json=body,
                                   allow_redirects=False, timeout=(5, 40))
        require(resp.status_code in (200, 201, 202, 204),
                'Ironic ' + method + ' HTTP ' + str(resp.status_code) +
                ' request=' + resp.headers.get('X-Openstack-Request-Id', '-'))
        return resp.json() if resp.content else {}

    def nodes(self):
        records = []
        path = '/nodes/detail?limit=500'
        seen = set()
        while True:
            result = self.call('GET', path)
            batch = result['nodes']
            require(not any(n['uuid'] in seen for n in batch), 'inconsistent Ironic pagination')
            records.extend(batch)
            if not result.get('next'):
                return records
            require(batch, 'empty page with next link')
            seen.update(n['uuid'] for n in batch)
            path = '/nodes/detail?limit=500&marker=' + str(UUID(batch[-1]['uuid']))

    def safe_inspection_interface(self):
        names = self.call('GET', '/drivers/redfish')['enabled_inspect_interfaces']
        for name in ('redfish-summary', 'no-inspect'):
            if name in names:
                return name
        raise Error('no safe out-of-band inspection interface enabled')


def create_body(record, c):
    hw = dict(record['inventory'], source='Redfish', serial_source='Redfish ComputerSystem',
              collected_at=datetime.now(timezone.utc).isoformat(timespec='seconds'))
    return {
        'name': record['name'], 'driver': 'redfish',
        'power_interface': 'redfish', 'management_interface': 'redfish',
        'network_interface': 'noop', 'boot_interface': 'ipxe', 'deploy_interface': 'direct',
        'driver_info': {
            'redfish_address': 'https://' + record['bmc'],
            'redfish_system_id': record['system_id'],
            'redfish_username': c['username'], 'redfish_password': c['password'],
            'redfish_verify_ca': c.get('ironic_verify_ca', True),
        },
        'extra': {'hardware_inventory': hw, 'enrolled_by': OWNER}
    }


def sync(api, record, c, apply):
    action, old = plan(record, api.nodes())
    prefix = dict(bmc=record['bmc'], serial=record['serial'], system_id=record['system_id'],
                  name=old['name'] if old else record['name'], model=record['inventory'].get('model'))
    if old:
        prefix.update(uuid=old['uuid'], state=old['provision_state'])
    if action == 'skip':
        return dict(prefix, action='skip', reason='busy, protected or incompatible')
    resume = (old and old['provision_state'] == 'enroll'
              and old.get('extra', {}).get('enrolled_by') == OWNER)
    if action == 'update':
        prefix['fields'] = [op['path'] for op in changes(record, old)]
    if not apply or (action == 'unchanged' and not resume):
        return dict(prefix, action='manage' if resume and action == 'unchanged' else action)
    if action == 'create':
        body = create_body(record, c)
        body['inspect_interface'] = api.safe_inspection_interface()
        result = api.call('POST', '/nodes', body)
        uid = str(UUID(result['uuid']))
    else:
        uid = str(UUID(old['uuid']))
        if action == 'update':
            api.call('PATCH', '/nodes/' + uid, changes(record, old))
    path = '/nodes/' + uid
    fresh = api.call('GET', path)
    verified, _ = plan(record, [fresh])
    require(fresh['uuid'] == uid and verified in ('unchanged', 'skip')
            and not changes(record, fresh), 'read-back verification failed')
    if verified == 'skip':
        return dict(prefix, action=action, uuid=uid, state=fresh['provision_state'])
    if (fresh.get('extra', {}).get('enrolled_by') == OWNER and
            fresh['provision_state'] == 'enroll'):
        api.call('PUT', path + '/states/provision', {'target': 'manage'})
        action = 'create+manage' if action == 'create' else 'manage'
        for _ in range(25):
            time.sleep(2)
            fresh = api.call('GET', path)
            if fresh['provision_state'] == 'manageable':
                break
            if fresh.get('last_error') and fresh['provision_state'] == 'enroll':
                break
        require(fresh['provision_state'] == 'manageable',
                'node enrolled; check Ironic state and last_error before retry')
    return dict(prefix, action=action, uuid=uid, state=fresh['provision_state'])


def unique(records, getter, label):
    values = [str(getter(r)).casefold() for r in records if getter(r)]
    require(len(values) == len(set(values)), 'duplicate ' + label + ' in input; stopped')


def describe(exc):
    if isinstance(exc, Error):
        return str(exc)
    if isinstance(exc, FileNotFoundError):
        return 'missing configuration or per-BMC credentials'
    return type(exc).__name__  # No response body or secrets in diagnostics.


def run(args):
    targets = json.loads(sys.stdin.read() if args.targets == '-' else secure_file(Path(args.targets)))
    require(isinstance(targets, list) and targets, 'expected a non-empty JSON list')
    targets = [{'bmc': item} if isinstance(item, str) else item for item in targets]
    # Accept temporary credentials only over a trusted pipe, never in the watched file.
    supplied = {}
    if args.targets == '-':
        for t in targets:
            if isinstance(t, dict) and 'auth' in t:
                supplied[t['bmc']] = t.pop('auth')
    unique(targets, target_ip, 'BMC')
    unique(targets, lambda t: t.get('name'), 'name')
    unique(targets, lambda t: t.get('serial'), 'serial')
    creds = {target_ip(t): credentials(t['bmc'], supplied.get(t['bmc'])) for t in targets}
    api = Ironic()
    records = []
    errors = 0
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [(t['bmc'], pool.submit(fetch, t, creds[t['bmc']])) for t in targets]
        for ip, task in futures:
            try:
                records.append(task.result())
            except Exception as exc:
                errors += 1
                print(json.dumps(dict(bmc=ip, error=describe(exc))), flush=True)
    unique(records, lambda r: r['serial'], 'discovered serial')
    unique(records, lambda r: r['name'], 'discovered name')
    unique(records, lambda r: r['inventory'].get('system_uuid'), 'hardware UUID')
    # Check all known identity conflicts before any metadata is changed.
    nodes = api.nodes()
    for record in records:
        try:
            plan(record, nodes)
        except Error as exc:
            raise Error(record['bmc'] + ': ' + str(exc)) from None
    for record in records:
        try:
            status = sync(api, record, creds[record['bmc']], args.apply)
            print(json.dumps(dict(status, apply=args.apply), ensure_ascii=False), flush=True)
        except Exception as exc:
            errors += 1
            print(json.dumps(dict(bmc=record['bmc'], error=describe(exc))), flush=True)
    return 1 if errors else 0


def main():
    import fcntl
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--targets', default=str(BASE / 'targets.json'),
                     help='root-only JSON list file, or - for trusted stdin')
    modes = cli.add_mutually_exclusive_group()
    modes.add_argument('--apply', action='store_true', help='enroll and sync safe summary fields')
    modes.add_argument('--dry-run', action='store_true', help='preview only (default)')
    args = cli.parse_args()
    require(os.geteuid() == 0, 'run as root on the controller')
    os.umask(0o077)
    with open('/run/ironic-redfish-sync.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return run(args)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        print(json.dumps({'error': describe(exc)}), file=sys.stderr)
        sys.exit(1)
