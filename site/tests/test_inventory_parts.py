"""Offline Redfish part collection with synthetic, already resolved resources."""
import unittest
from unittest.mock import patch

from parts import collect


SYSTEM = '/redfish/v1/Systems/demo'
SERIAL = 'TEST-SERVER'
HARDWARE_UUID = '00000000-0000-4000-8000-000000000abc'
GIB = 1024 ** 3


def members(*items):
    return {'Members': list(items), 'Members@odata.count': len(items)}


class InventoryPartsTests(unittest.TestCase):
    def setUp(self):
        disks = [
            {'Name': sn, 'SerialNumber': sn, 'Model': 'SSD', 'CapacityBytes': size * GIB}
            for sn, size in [('A', 100), ('B', 120)]
        ]
        self.volume = {'Name': 'mirror', 'RAIDType': 'RAID1', 'CapacityBytes': 100 * GIB,
                       'Links': {'Drives': disks}}
        self.ports = [
            {'PhysicalPortNumber': i, 'AssociatedNetworkAddresses': [f'02:00:00:00:aa:0{i}']}
            for i in (1, 2)
        ]
        # The chassis repeats one RAID member and lists an empty bay.
        self.repeated = dict(disks[0])
        chassis = {
            'Drives': members(self.repeated, {'Name': 'Empty bay'}),
            'NetworkAdapters': members({'Model': 'NIC', 'NetworkPorts': members(*self.ports)}),
        }
        self.system = {
            'SerialNumber': SERIAL, 'UUID': HARDWARE_UUID.upper(), 'Model': 'NF5468M6',
            'Links': {'Chassis': [chassis]},
            'ProcessorSummary': {'Count': 1},
            'Processors': members({'ProcessorType': 'CPU', 'Socket': 'CPU0', 'Model': 'Test CPU'}),
            'MemorySummary': {'TotalSystemMemoryGiB': 8},
            'Memory': members({'DeviceLocator': 'A1', 'CapacityMiB': 8192}),
            'Storage': members({'Drives': disks, 'Volumes': members(self.volume)}),
        }

    def read(self):
        def get(ref):
            return self.system if ref == SYSTEM else ref

        return collect(get, SYSTEM, SERIAL, HARDWARE_UUID)

    def test_compatible_models_share_the_same_inventory_format(self):
        for model in ('NF5468M6', 'Example Server 2'):
            with self.subTest(model=model):
                self.system['Model'] = model
                data = self.read()
                self.assertEqual(data['source'], 'Redfish')
                self.assertEqual(data['processors'][0]['socket'], 'CPU0')
                self.assertEqual(data['memory_modules'][0]['size_mib'], 8192)
                self.assertCountEqual([d['serial_number'] for d in data['drives']], ['A', 'B'])
                self.assertEqual(data['volumes'][0]['capacity_bytes'], 100 * GIB)
                self.assertEqual(len(data['nics']), 2)

    def test_oversized_raid1_omits_capacity_but_keeps_members(self):
        self.volume['CapacityBytes'] = 110 * GIB
        volume, = self.read()['volumes']
        self.assertNotIn('capacity_bytes', volume)
        self.assertEqual(volume['member_serials'], ['A', 'B'])

    def test_conflicting_physical_disk_reports_are_rejected(self):
        self.repeated['CapacityBytes'] += GIB
        with self.assertRaises(ValueError):
            self.read()

    def test_rejects_replaced_server_or_inconsistent_summary(self):
        for field, invalid in (
            ('SerialNumber', 'OTHER-SERVER'),
            ('UUID', '00000000-0000-4000-8000-000000000def'),
            ('ProcessorSummary', {'Count': 2}),
            ('MemorySummary', {'TotalSystemMemoryGiB': 16}),
        ):
            with self.subTest(field=field):
                with patch.dict(self.system, {field: invalid}), self.assertRaises(ValueError):
                    self.read()

    def test_duplicate_port_mac_ignores_case(self):
        self.ports[1]['AssociatedNetworkAddresses'] = ['02:00:00:00:AA:01']
        with self.assertRaises(ValueError):
            self.read()
