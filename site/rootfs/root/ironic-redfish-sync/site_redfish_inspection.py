"""Controller-local Ironic interface for ComputerSystem summary inspection.
No in-band fallback, boot, port, disk, firmware or power operations.
"""
from datetime import datetime, timezone
from uuid import UUID

from ironic.common import exception, states
from ironic.drivers import base
from ironic.drivers import redfish
from ironic.drivers.modules import inspect_utils
from ironic.drivers.modules.redfish import utils as rf


def fail(reason):
    raise exception.HardwareInspectionFailure(error=reason)


def read_summary(data, previous):
    serial = str(data.get('SerialNumber') or '').strip()
    if not serial or serial.lower() in ('unknown', 'none', 'n/a', '0'):
        fail('Missing BMC system serial number')
    if previous.get('serial_number') and previous['serial_number'].casefold() != serial.casefold():
        fail('Serial mismatch, refusing to update another system')
    cpu = data.get('ProcessorSummary') or {}
    mem = data.get('MemorySummary') or {}
    gib = mem.get('TotalSystemMemoryGiB')
    sockets = cpu.get('Count')
    if not isinstance(gib, (int, float)) or gib <= 0 or not isinstance(sockets, int) or sockets <= 0:
        fail('Incomplete Redfish ComputerSystem CPU or memory summary')
    stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
    vendor = {'serial_number': serial}
    inventory = {'system_vendor': vendor, 'memory': {'physical_mb': int(gib*1024)},
                 'cpu': {'socket_count': sockets}}
    # ProcessorSummary.Count is a socket count, not the thread count used by IPA.
    summary = {'serial_number': serial, 'serial_source': 'Redfish ComputerSystem',
               'memory_gib': gib, 'cpu_count': sockets, 'redfish_summary_at': stamp}
    for key, value in (('model', data.get('Model')), ('manufacturer', data.get('Manufacturer')),
                       ('bios_version', data.get('BiosVersion')), ('cpu_model', cpu.get('Model'))):
        if isinstance(value, str) and value.strip():
            summary[key] = value.strip()
    if 'model' in summary:
        vendor['product_name'] = summary['model']
    if 'manufacturer' in summary:
        vendor['manufacturer'] = summary['manufacturer']
    if 'bios_version' in summary:
        inventory['bios'] = {'version': summary['bios_version']}
    if 'cpu_model' in summary:
        inventory['cpu']['model_name'] = summary['cpu_model']
    if data.get('UUID'):
        try:
            hw = UUID(str(data['UUID']))
        except ValueError:
            fail('Invalid BMC system UUID')
        if hw.int not in (0, (1 << 128)-1):
            if previous.get('system_uuid') and previous['system_uuid'].lower() != str(hw):
                fail('System UUID mismatch')
            vendor['system_uuid'] = summary['system_uuid'] = str(hw)
    return inventory, summary


class SummaryInspect(base.InspectInterface):
    def get_properties(self):
        return rf.COMMON_PROPERTIES.copy()

    def validate(self, task):
        rf.parse_driver_info(task.node)

    def abort(self, task):
        # This synchronous interface never creates a ramdisk or boot override.
        return None

    def inspect_hardware(self, task):
        node = task.node
        extra = dict(node.extra or {})
        old = extra.get('hardware_inventory') or {}
        system = rf.get_system(node)
        inventory, values = read_summary(system.json, old)
        plugin = {'source': 'redfish-summary', 'collected_at': values['redfish_summary_at'],
                  'scope': 'ComputerSystem summary only; no disk or network inspection'}
        inspect_utils.store_inspection_data(node, inventory, plugin, task.context)
        extra['hardware_inventory'] = {'source': 'Redfish',
                                        'collected_at': values['redfish_summary_at'],
                                        **old, **values}
        node.extra = extra
        node.save()
        return states.MANAGEABLE


class SiteRedfishHardware(redfish.RedfishHardware):
    @property
    def supported_inspect_interfaces(self):
        # Append to preserve the existing order and defaults for other nodes.
        return list(super().supported_inspect_interfaces) + [SummaryInspect]
