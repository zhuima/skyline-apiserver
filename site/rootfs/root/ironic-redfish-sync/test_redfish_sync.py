import unittest
from copy import deepcopy
from unittest.mock import patch

from redfish_sync import OWNER, Error, discover, plan, sync


BMC = '192.0.2.10'
OTHER_BMC = '192.0.2.90'
NAME = 'lab-node-07'
SERIAL = 'LAB-SERIAL-007'
SYSTEM = '/redfish/v1/Systems/NodeA'
VENDOR_SYSTEMS = '/redfish/v1/Oem/Example/ComputeSystems'
VENDOR_SYSTEM = VENDOR_SYSTEMS + '/Slot07'


class RedfishFixture:
    def __init__(self, resources):
        self.resources = resources
        self.calls = []

    def get(self, path):
        self.calls.append(path)
        if path not in self.resources:
            raise Error(f'Redfish fixture has no resource at {path}')
        return deepcopy(self.resources[path])


def computer_system(serial=SERIAL):
    return {
        'SerialNumber': serial,
        'Manufacturer': 'Example Hardware',
        'Model': 'Test Rack Server',
        'BiosVersion': 'Test BIOS 1.0',
        'ProcessorSummary': {'Count': 2, 'Model': 'Test CPU'},
        'MemorySummary': {'TotalSystemMemoryGiB': 128},
    }


def redfish_fixture(systems, collection='/redfish/v1/Systems'):
    return RedfishFixture({
        '/redfish/v1/': {'Systems': {'@odata.id': collection}},
        collection: {'Members': [{'@odata.id': path} for path in systems]},
        **systems,
    })


def discovered_record(system_id=SYSTEM):
    return {
        'bmc': BMC,
        'system_id': system_id,
        'serial': SERIAL,
        'name': NAME,
        'inventory': {
            'serial_number': SERIAL,
            'manufacturer': 'Example Hardware',
            'model': 'Test Rack Server',
        },
    }


def ironic_node(record):
    return {
        'uuid': '00000000-0000-4000-8000-000000000007',
        'name': record['name'],
        'driver': 'redfish',
        'driver_info': {
            'redfish_address': 'https://' + record['bmc'],
            'redfish_system_id': record['system_id'],
        },
        'extra': {'hardware_inventory': deepcopy(record['inventory'])},
        'provision_state': 'manageable',
        'maintenance': False,
        'power_state': 'power off',
    }


class DiscoverTests(unittest.TestCase):
    def test_selects_expected_serial_using_vendor_collection_and_system_links(self):
        fixture = redfish_fixture({
            VENDOR_SYSTEMS + '/Slot03': computer_system('LAB-SERIAL-003'),
            VENDOR_SYSTEM: computer_system(),
        }, collection=VENDOR_SYSTEMS)

        result = discover({'bmc': BMC, 'name': NAME, 'serial': SERIAL}, fixture.get)

        self.assertEqual(result['bmc'], BMC)
        self.assertEqual(result['system_id'], VENDOR_SYSTEM)
        self.assertEqual(result['serial'], SERIAL)
        self.assertEqual(result['name'], NAME)
        self.assertEqual(result['inventory']['serial_number'], SERIAL)
        self.assertEqual(result['inventory']['model'], 'Test Rack Server')
        self.assertIn(VENDOR_SYSTEMS, fixture.calls)
        self.assertIn(VENDOR_SYSTEM, fixture.calls)

    def test_single_system_with_no_expected_serial_has_stable_generated_name(self):
        fixture = redfish_fixture({SYSTEM: computer_system()})

        first = discover({'bmc': BMC}, fixture.get)
        second = discover({'bmc': BMC}, fixture.get)

        self.assertEqual(first['serial'], SERIAL)
        self.assertIsInstance(first['name'], str)
        self.assertTrue(first['name'].strip())
        self.assertEqual(first['name'], second['name'])

    def test_multiple_systems_without_expected_serial_are_ambiguous(self):
        fixture = redfish_fixture({
            SYSTEM: computer_system(),
            '/redfish/v1/Systems/NodeB': computer_system('LAB-SERIAL-008'),
        })

        with self.assertRaises(Error):
            discover({'bmc': BMC, 'name': NAME}, fixture.get)

    def test_empty_or_mismatched_firmware_serial_is_rejected(self):
        for actual, expected in (('', None), ('   ', None), ('LAB-SERIAL-008', SERIAL)):
            with self.subTest(actual=actual, expected=expected):
                fixture = redfish_fixture({SYSTEM: computer_system(actual)})
                target = {'bmc': BMC, 'name': NAME}
                if expected is not None:
                    target['serial'] = expected

                with self.assertRaises(Error):
                    discover(target, fixture.get)

    def test_cross_host_system_links_are_rejected_before_fetching_them(self):
        for level in ('collection', 'member'):
            with self.subTest(level=level):
                fixture = redfish_fixture({SYSTEM: computer_system()})
                foreign = 'https://' + OTHER_BMC
                if level == 'collection':
                    link = foreign + '/redfish/v1/Systems'
                    fixture.resources['/redfish/v1/']['Systems']['@odata.id'] = link
                else:
                    link = foreign + SYSTEM
                    fixture.resources['/redfish/v1/Systems']['Members'][0]['@odata.id'] = link

                with self.assertRaises(Error):
                    discover({'bmc': BMC, 'serial': SERIAL}, fixture.get)
                self.assertNotIn(link, fixture.calls)


class PlanTests(unittest.TestCase):
    def test_new_identity_creates_and_repeated_sync_uses_existing_node(self):
        record = discovered_record()
        self.assertEqual(plan(record, []), ('create', None))

        node = ironic_node(record)
        action, existing = plan(record, [node])

        self.assertEqual(action, 'unchanged')
        self.assertEqual(existing['uuid'], node['uuid'])

    def test_changed_system_path_updates_same_identity(self):
        node = ironic_node(discovered_record())
        changed_record = discovered_record(VENDOR_SYSTEM)

        action, existing = plan(changed_record, [node])

        self.assertEqual(action, 'update')
        self.assertEqual(existing['uuid'], node['uuid'])
        self.assertEqual(node['driver_info']['redfish_system_id'], SYSTEM)

    def test_same_name_with_different_serial_is_a_conflict(self):
        record = discovered_record()
        node = ironic_node(record)
        node['driver_info']['redfish_address'] = 'https://' + OTHER_BMC
        node['extra']['hardware_inventory']['serial_number'] = 'LAB-SERIAL-008'

        with self.assertRaises(Error):
            plan(record, [node])

    def test_same_serial_on_different_bmc_is_a_conflict(self):
        record = discovered_record()
        node = ironic_node(record)
        node['name'] = 'lab-node-other'
        node['driver_info']['redfish_address'] = 'https://' + OTHER_BMC

        with self.assertRaises(Error):
            plan(record, [node])

    def test_busy_or_non_redfish_node_does_not_create_or_update(self):
        record = discovered_record(VENDOR_SYSTEM)
        for state, driver in (('deploying', 'redfish'), ('cleaning', 'redfish'), ('manageable', 'ipmi')):
            with self.subTest(state=state, driver=driver):
                node = ironic_node(discovered_record())
                node['provision_state'] = state
                node['driver'] = driver
                if driver == 'ipmi':
                    node['driver_info'] = {'ipmi_address': BMC}
                original_node = deepcopy(node)

                try:
                    action, _ = plan(record, [node])
                except Error:
                    pass
                else:
                    self.assertEqual(action, 'skip')
                self.assertEqual(node, original_node)


NODE_UUID = '00000000-0000-4000-8000-000000000007'
HARDWARE_UUID = '00000000-0000-4000-8000-000000000042'
NODE_PATH = '/nodes/' + NODE_UUID
PROVISION_PATH = NODE_PATH + '/states/provision'
NEW_CREDENTIALS = {'username': 'fixture-operator', 'password': 'fixture-password'}


class IronicFixture:
    def safe_inspection_interface(self):
        return 'redfish-summary'

    def __init__(self, node=None):
        self.node = deepcopy(node)
        self.calls = []

    def nodes(self):
        return [deepcopy(self.node)] if self.node else []

    def call(self, method, path, body=None):
        self.calls.append((method, path, deepcopy(body)))
        if (method, path) == ('POST', '/nodes') and self.node is None:
            self.node = dict(deepcopy(body), uuid=NODE_UUID, provision_state='enroll')
        elif self.node and (method, path) == ('GET', NODE_PATH):
            pass
        elif self.node and (method, path) == ('PATCH', NODE_PATH):
            for operation in body:
                if operation['op'] != 'add':
                    raise AssertionError(f'Unexpected patch operation: {operation["op"]}')
                *parents, field = operation['path'].lstrip('/').split('/')
                resource = self.node
                for parent in parents:
                    resource = resource[parent]
                resource[field] = deepcopy(operation['value'])
        elif self.node and (method, path) == ('PUT', PROVISION_PATH):
            if self.node['provision_state'] != 'enroll' or body != {'target': 'manage'}:
                raise AssertionError('Expected manage transition from enroll')
            self.node['provision_state'] = 'manageable'
        else:
            raise AssertionError(f'Unexpected Ironic call: {method} {path}')
        return deepcopy(self.node)


class SyncTests(unittest.TestCase):
    def test_creates_and_manages_new_node_then_reuses_it_without_writing(self):
        api = IronicFixture()
        record = discovered_record()
        record['inventory']['system_uuid'] = HARDWARE_UUID

        with patch('redfish_sync.time.sleep') as sleep:
            first = sync(api, record, NEW_CREDENTIALS, apply=True)

        self.assertEqual(first['action'], 'create+manage')
        self.assertEqual(first['uuid'], NODE_UUID)
        self.assertEqual(first['state'], 'manageable')
        self.assertEqual([(method, path) for method, path, _ in api.calls], [
            ('POST', '/nodes'), ('GET', NODE_PATH), ('PUT', PROVISION_PATH), ('GET', NODE_PATH),
        ])
        body = api.calls[0][2]
        self.assertEqual(body['driver'], 'redfish')
        self.assertEqual(body['inspect_interface'], 'redfish-summary')
        self.assertEqual(body['driver_info']['redfish_address'], 'https://' + BMC)
        self.assertEqual(body['driver_info']['redfish_system_id'], SYSTEM)
        self.assertEqual(body['extra']['hardware_inventory']['system_uuid'], HARDWARE_UUID)
        self.assertEqual(api.calls[2][2], {'target': 'manage'})
        sleep.assert_called_once()

        api.calls.clear()
        original_node = deepcopy(api.node)
        repeated = sync(api, record, NEW_CREDENTIALS, apply=True)

        self.assertEqual(repeated['action'], 'unchanged')
        self.assertEqual(repeated['uuid'], NODE_UUID)
        self.assertEqual(api.calls, [])
        self.assertEqual(api.node, original_node)

    def test_existing_node_only_gains_hardware_uuid(self):
        record = discovered_record()
        node = ironic_node(record)
        node['boot_interface'] = 'pxe'
        node['ports'] = [{'rel': 'self', 'href': NODE_PATH + '/ports'}]
        node['extra']['asset_tag'] = 'EXAMPLE-ASSET-007'
        node['extra']['hardware_inventory'].update({
            'collected_at': '2026-01-02T03:04:05+00:00',
            'nics': [{'mac_address': '02:00:00:00:00:07'}],
            'drives': [{'serial_number': 'EXAMPLE-DISK-01'}],
        })
        node['driver_info'].update({
            'redfish_username': 'fixture-legacy-operator',
            'redfish_password': 'fixture-legacy-password',
            'redfish_verify_ca': '/fixtures/legacy-ca.pem',
        })
        api = IronicFixture(node)
        record['inventory']['system_uuid'] = HARDWARE_UUID

        status = sync(api, record, NEW_CREDENTIALS, apply=True)

        self.assertEqual((status['action'], status['uuid']), ('update', NODE_UUID))
        self.assertEqual(api.calls, [
            ('PATCH', NODE_PATH, [{
                'op': 'add', 'path': '/extra/hardware_inventory/system_uuid', 'value': HARDWARE_UUID,
            }]),
            ('GET', NODE_PATH, None),
        ])
        node['extra']['hardware_inventory']['system_uuid'] = HARDWARE_UUID
        self.assertEqual(api.node, node)

    def test_busy_node_is_skipped_without_writing(self):
        record = discovered_record()
        node = ironic_node(record)
        node['provision_state'] = 'deploying'
        api = IronicFixture(node)
        record['inventory']['system_uuid'] = HARDWARE_UUID

        status = sync(api, record, NEW_CREDENTIALS, apply=True)

        self.assertEqual((status['action'], status['state']), ('skip', 'deploying'))
        self.assertEqual(api.calls, [])
        self.assertEqual(api.node, node)

    def test_dry_run_does_not_create_update_or_manage(self):
        record = discovered_record()
        existing = ironic_node(record)
        enrolled = ironic_node(record)
        enrolled['provision_state'] = 'enroll'
        enrolled['extra']['enrolled_by'] = OWNER
        enrolled['extra']['hardware_inventory']['system_uuid'] = HARDWARE_UUID
        record['inventory']['system_uuid'] = HARDWARE_UUID

        for action, node in (('create', None), ('update', existing), ('manage', enrolled)):
            with self.subTest(action=action):
                api = IronicFixture(node)

                status = sync(api, record, NEW_CREDENTIALS, apply=False)

                self.assertEqual(status['action'], action)
                self.assertEqual(api.calls, [])
                self.assertEqual(api.node, node)

    def test_retry_resumes_managing_its_enrolled_node_without_recreating_it(self):
        record = discovered_record()
        node = ironic_node(record)
        node['provision_state'] = 'enroll'
        node['extra']['enrolled_by'] = OWNER
        api = IronicFixture(node)

        with patch('redfish_sync.time.sleep') as sleep:
            status = sync(api, record, NEW_CREDENTIALS, apply=True)

        self.assertEqual((status['action'], status['state']), ('manage', 'manageable'))
        self.assertEqual(api.calls, [
            ('GET', NODE_PATH, None),
            ('PUT', PROVISION_PATH, {'target': 'manage'}),
            ('GET', NODE_PATH, None),
        ])
        sleep.assert_called_once()


if __name__ == '__main__':
    unittest.main()
