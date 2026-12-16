"""Read and validate Redfish parts without starting the host or accessing its OS."""
import json
import re
import ssl
import time
from datetime import datetime, timezone

import urllib3
import redfish_sync as rf


class InventoryError(ValueError):
    """Fixed diagnostic only. Never include a URL, response body or credential."""


def check(ok, why):
    if not ok:
        raise InventoryError(why)


def text(value):
    return rf.clean(value)


def compact(**fields):
    return {k: v for k, v in fields.items() if v is not None and v != ''}


def positive(value):
    return value if type(value) is int and value > 0 else None


def public(item):
    return (item.get('Oem') or {}).get('Public') or {}


class ControllerUnavailable(Exception):
    """The BMC lists a RAID controller but explicitly reports it unavailable."""


class Reader:
    def __init__(self, address):
        self.ip = address
        c = rf.credentials(address)
        pin = c.get('fingerprint_sha256')
        ca = c.get('ironic_verify_ca', True)
        check(pin or ca, 'expected a trusted BMC certificate')
        self.conn = urllib3.HTTPSConnectionPool(
            address, port=443, timeout=urllib3.Timeout(connect=4, read=14),
            retries=False, assert_fingerprint=pin,
            cert_reqs=ssl.CERT_NONE if pin else ssl.CERT_REQUIRED,
            ca_certs=ca if isinstance(ca, str) else None)
        self.headers = urllib3.make_headers(basic_auth=c['username'] + ':' + c['password'])
        self.headers['Accept'] = 'application/json'
        self.cache = {}

    def __call__(self, ref):
        url = rf.safe_path(ref if isinstance(ref, str) else ref['@odata.id'], self.ip)
        check((url == '/redfish/v1/Systems' or url.startswith(('/redfish/v1/Systems/', '/redfish/v1/Chassis/')))
              and '?' not in url and '%' not in url, 'unexpected resource')
        if url not in self.cache:
            check(len(self.cache) < 100, 'too many resources')
            for attempt in range(2):
                response = self.conn.request('GET', url, headers=self.headers, redirect=False)
                if response.status == 200:
                    try:
                        obj = json.loads(response.data)
                    except ValueError:
                        obj = None
                    if isinstance(obj, dict) and str(obj.get('@odata.id')).rstrip('/') == url.rstrip('/'):
                        self.cache[url] = obj
                        break
                elif response.status == 500 and re.fullmatch(
                        r'/redfish/v1/Systems/[^/]+/Storage/[^/]+', url):
                    # Some firmware advertises a controller even when it cannot read it.
                    # Only this explicit response permits a chassis-only storage snapshot.
                    error = json.loads(response.data)
                    if isinstance(error, dict) and error.get('error') == 'There are no RAID Controller Available':
                        raise ControllerUnavailable
                elif response.status not in (429, 500, 502, 503, 504):
                    raise InventoryError('Redfish resource unavailable')
                if attempt:
                    raise InventoryError('invalid or incomplete response')
                time.sleep(2)
        return self.cache[url]


def collect(get, path, serial, hw_uuid):
    def members(ref):
        table = get(ref)
        refs = table['Members']
        check(isinstance(refs, list) and len(refs) == table.get('Members@odata.count', len(refs))
              and not table.get('Members@odata.nextLink') and not table.get('@odata.nextLink'),
              'incomplete collection')
        return [get(item) for item in refs]

    sys = get(path)
    check(text(sys['SerialNumber']) == serial and sys['UUID'].lower() == hw_uuid,
          'hardware identity mismatch')
    ch = sys['Links']['Chassis']
    check(len(ch) == 1, 'ambiguous chassis')
    chassis = get(ch[0])
    cpus = [compact(name=text(p.get('Name')), socket=text(p.get('Socket')),
                    model=text(p['Model']), core_count=positive(p.get('TotalCores')),
                    thread_count=positive(p.get('TotalThreads')), speed_mhz=positive(p.get('MaxSpeedMHz')),
                    serial_number=text(public(p).get('SerialNumber')))
            for p in members(sys['Processors']) if p.get('ProcessorType') == 'CPU']
    dimms = [compact(name=text(d.get('Name')), locator=text(d.get('DeviceLocator')),
                     size_mib=positive(d['CapacityMiB']), memory_type=text(d.get('MemoryDeviceType')),
                     speed_mhz=positive(d.get('OperatingSpeedMhz')), manufacturer=text(d.get('Manufacturer')),
                     serial_number=text(d.get('SerialNumber')), part_number=text(d.get('PartNumber')))
             for d in members(sys['Memory']) if positive(d.get('CapacityMiB'))]
    check(len(cpus) == sys['ProcessorSummary']['Count'] == len({p['socket'] for p in cpus})
          and len(dimms) == len({d['locator'] for d in dimms})
          and sum(d['size_mib'] for d in dimms) == sys['MemorySummary']['TotalSystemMemoryGiB'] * 1024,
          'CPU or memory totals disagree')
    drives, volumes = {}, []

    def drive(d, source):
        sn = text(d.get('SerialNumber'))
        cap = positive(d.get('CapacityBytes'))
        model = text(d.get('Model'))
        # This BMC also emits empty chassis placeholders for RAID bays.
        if source == 'Chassis' and not (sn or cap or model):
            return
        check(sn and cap and model, 'incomplete drive')
        row = compact(name=text(d['Name']), model=model, serial_number=sn, capacity_bytes=cap,
                      media_type=text(d.get('MediaType')), protocol=text(d.get('Protocol')),
                      source='Redfish', resource=source)
        if sn in drives:
            check(drives[sn]['capacity_bytes'] == cap and drives[sn]['model'] == model,
                  'conflicting drive identity')
        else:
            drives[sn] = row

    storage_status = 'complete'
    try:
        controllers = members(sys['Storage'])
    except ControllerUnavailable:
        controllers = []
        storage_status = 'controller_unavailable'
    for raid in controllers:
        refs = raid['Drives']
        check(len(refs) == raid.get('Drives@odata.count', len(refs)), 'incomplete RAID members')
        for ref in refs:
            drive(get(ref), 'Storage')
        for v in members(raid['Volumes']):
            member_refs = v['Links']['Drives']
            check(member_refs and all(ref in refs for ref in member_refs), 'unknown RAID member')
            disks = [get(ref) for ref in member_refs]
            size = positive(v.get('CapacityBytes'))
            kind = text(v.get('RAIDType'))
            # A RAID1 cannot exceed its smallest member. Do not invent a usable capacity.
            if size and kind == 'RAID1' and size > min(d['CapacityBytes'] for d in disks):
                size = None
            volumes.append(compact(name=text(v['Name']), raid_type=kind, member_count=len(disks),
                                   member_serials=[text(d['SerialNumber']) for d in disks],
                                   capacity_bytes=size, source='Redfish'))
    for d in members(chassis['Drives']):
        drive(d, 'Chassis')

    ports = []
    for adapter in members(chassis['NetworkAdapters']):
        rows = members(adapter['NetworkPorts'])
        check(len(rows) == public(adapter).get('PortNumber', len(rows)), 'partial adapter')
        for p in rows:
            macs = [m.lower() for m in p['AssociatedNetworkAddresses']
                    if isinstance(m, str) and re.fullmatch('(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', m)]
            check(len(macs) == 1 and macs[0] != '00:00:00:00:00:00'
                  and not int(macs[0][:2], 16) & 1, 'missing or ambiguous port identity')
            limit = re.fullmatch(r'(\d+)Mb/s', text(public(p).get('PortMaxSpeed')))
            ports.append(compact(name=text(adapter['Model']) + ' · 端口 ' + str(p['PhysicalPortNumber']),
                                 slot=public(adapter).get('SlotNumber'), model=text(adapter['Model']),
                                 mac_address=macs[0], max_speed_mbps=int(limit[1]) if limit else None,
                                 link_status=text(p.get('LinkStatus')), source='Redfish'))
    check(drives and ports and len(ports) == len({p['mac_address'] for p in ports}), 'empty or duplicate devices')
    return dict(processors=cpus, memory_modules=dimms, drives=list(drives.values()), volumes=volumes,
                nics=ports, source='Redfish', storage_status=storage_status,
                collected_at=datetime.now(timezone.utc).isoformat(timespec='seconds'))
