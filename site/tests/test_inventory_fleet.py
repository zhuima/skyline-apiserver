"""Synthetic Ironic nodes. No real BMC, credentials, or host operations."""
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

import refresh as inv
import parts


def node(index, state='available', **overrides):
    return dict(dict(uuid=str(UUID(int=index)), driver='redfish',
                     provision_state=state, inspect_interface='agent',
                     driver_info={'redfish_address': f'https://192.0.2.{index}'},
                     extra={'keep': 'other metadata'}), **overrides)


def result(index):
    stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
    return dict(serial_number=f'EXAMPLE{index}', system_uuid=str(UUID(int=index + 500)),
                source='Redfish', storage_status='complete', collected_at=stamp,
                redfish_summary_at=stamp, detail_for_summary_at=stamp,
                **{k: [] for k in inv.ARRAYS})


class API:
    def __init__(self, *nodes):
        self.items = {n['uuid']: n for n in nodes}
        self.writes = []

    def nodes(self):
        return deepcopy(list(self.items.values()))

    def call(self, method, path, body=None):
        uid = path.split('/')[2].split('?')[0]
        n = self.items[uid]
        if method == 'GET':
            return deepcopy(n)
        assert method == 'PATCH' and path == '/nodes/' + uid
        self.writes.append(uid)
        for op in body:
            assert op['op'] == 'add'
            fields = op['path'].split('/')[1:]
            assert fields[:2] == ['extra', 'hardware_inventory']
            parent = n
            for field in fields[:-1]:
                parent = parent[field]
            parent[fields[-1]] = deepcopy(op['value'])


class FleetTests(unittest.TestCase):
    def setUp(self):
        self.out = StringIO()
        for p in (patch.object(inv, 'known_serials', return_value={}),
                  patch.object(inv.rf, 'credentials'),
                  patch.object(inv, 'snapshot', side_effect=lambda n, *_: result(UUID(n['uuid']).int)),
                  redirect_stdout(self.out)):
            self.enter(p)

    def enter(self, ctx):
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def test_dynamic_nodes_old_sources_and_idempotence(self):
        live = node(10, 'active', instance_uuid=str(UUID(int=999)))
        old = node(20)
        old['extra']['hardware_inventory'] = {'source': 'Redfish / Ubuntu', 'notes': 'retain'}
        api = API(live, old, node(30, 'manageable'))
        self.assertEqual(inv.run(api), 0)
        self.assertFalse(api.writes)
        self.assertEqual(inv.run(api, True), 0)
        self.assertCountEqual(api.writes, list(api.items))
        self.assertEqual(inv.rf.inventory(old)['notes'], 'retain')
        self.assertEqual(old['extra']['keep'], 'other metadata')
        self.assertEqual(live['provision_state'], 'active')
        newcomer = node(40)
        api.items[newcomer['uuid']] = newcomer
        self.assertEqual(inv.run(api, True), 0)
        self.assertEqual(api.writes[-1], newcomer['uuid'])
        self.assertEqual(len(api.writes), 4)
        inv.rf.inventory(old)['redfish_summary_at'] = 'another summary'
        self.assertEqual(inv.run(api, True), 0)
        self.assertEqual(api.writes[4:], [old['uuid']])

    def test_excluded_nodes_and_untrusted_addresses(self):
        api = API(node(1, 'deploying'), node(2, 'enroll'), node(3, maintenance=True),
                  node(4, target_power_state='rebooting'), node(5, protected=True),
                  node(6, driver='ipmi'), node(7, reservation='busy'), node(8, retired=True),
                  node(9, target_provision_state='active'),
                  node(11, driver_info={'redfish_address': 'https://127.0.0.1'}),
                  node(12, driver_info={'redfish_address': 'http://192.0.2.12'}),
                  node(13, driver_info={'redfish_address': 'https://a@192.0.2.13'}),
                  node(14, driver_info={'redfish_address': 'https://192.0.2.14:444'}))
        inv.run(api, True)
        inv.snapshot.assert_not_called()
        self.assertFalse(api.writes)

    def test_duplicate_address_and_identity(self):
        a, b = node(10), node(20)
        with patch.dict(b, driver_info=a['driver_info']):
            inv.run(API(a, b), True)
            inv.snapshot.assert_not_called()
        inv.snapshot.side_effect = lambda *_: result(22)
        api = API(a, b)
        self.assertEqual(inv.run(api, True), 1)
        self.assertFalse(api.writes)

    def test_isolation_redaction_backoff_and_credential_gate(self):
        def read(n, ip, expected):
            if ip.endswith('.15'):
                raise RuntimeError('SHOULD_NOT_APPEAR')
            return result(20)

        def credential(ip):
            if ip.endswith('.14'):
                raise FileNotFoundError

        inv.rf.credentials.side_effect = credential
        inv.snapshot.side_effect = read
        api = API(node(14), node(15), node(20))
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(inv.run(api, True, runtime=Path(tmp)), 1)
            self.assertEqual(api.writes, [node(20)['uuid']])
            inv.run(api, True, runtime=Path(tmp))
            self.assertEqual(inv.snapshot.call_count, 2)
        self.assertNotIn('SHOULD_NOT_APPEAR', self.out.getvalue())

    def test_change_during_read_cancels_write(self):
        for changed in [{'reservation': 'busy'}, {'provision_state': 'cleaning'},
                        {'driver_info': {}}, {'instance_uuid': 'new'},
                        {'extra': {'hardware_inventory': {'collected_at': 'updated'}}}]:
            original = node(20)
            api = API(dict(original, **changed))
            with self.assertRaises(ValueError):
                inv.write_verified(api, original, result(20))
            self.assertFalse(api.writes)


class SnapshotTests(unittest.TestCase):
    def test_time_and_retry_policy(self):
        full = result(9)
        now = datetime.fromisoformat(full['collected_at']).timestamp()
        self.assertFalse(inv.due(full, now + 1000, inv.INTERVAL))
        self.assertTrue(inv.due(full, now + inv.INTERVAL, inv.INTERVAL))
        full['storage_status'] = 'controller_unavailable'
        self.assertFalse(inv.due(full, now + 100, inv.INTERVAL))
        self.assertTrue(inv.due(full, now + inv.RETRY, inv.INTERVAL))

    def test_first_enrollment_identity_and_old_storage(self):
        n = node(8)
        prior = {'collected_at': 'before', 'drives': [{'name': 'old OS disk'}],
                 'source': 'Redfish / Ubuntu'}
        n['extra']['hardware_inventory'] = prior
        system = {'SerialNumber': 'DEV8', 'UUID': str(UUID(int=400)),
                  'ProcessorSummary': {'Count': 1}, 'MemorySummary': {'TotalSystemMemoryGiB': 8}}
        detail = {'storage_status': 'controller_unavailable', 'drives': [{'name': 'NVMe'}]}
        with patch.object(inv, 'Reader') as cls, patch.object(inv, 'collect', return_value=detail):
            cls.return_value.side_effect = [
                {'Members': [{'@odata.id': '/redfish/v1/Systems/demo'}]}, system]
            found = inv.snapshot(n, '192.0.2.8', 'DEV8')
            self.assertEqual(found['previous_storage']['drives'], prior['drives'])
            self.assertEqual(found['drives'], [{'name': 'NVMe'}])
            cls.return_value.conn.close.assert_called_once()
            cls.return_value.side_effect = [{'Members': [{}, {}]}]
            with self.assertRaises(ValueError):
                inv.snapshot(n, '192.0.2.8', None)
            n['driver_info']['redfish_system_id'] = '/redfish/v1/Systems/demo'
            cls.return_value.side_effect = [system, system]
            with self.assertRaises(ValueError):
                inv.snapshot(n, '192.0.2.8', 'OTHER')
            prior['system_uuid'] = str(UUID(int=500))
            with self.assertRaises(ValueError):
                inv.snapshot(n, '192.0.2.8', 'DEV8')

    def test_offline_empty_summary_preserves_details_and_retries_on_power_on(self):
        n = node(8, 'active', power_state='power off')
        old = result(8)
        old['drives'] = [{'name': 'old disk'}]
        n['extra']['hardware_inventory'] = deepcopy(old)
        system = {'SerialNumber': old['serial_number'], 'UUID': old['system_uuid'],
                  'PowerState': 'Off', 'ProcessorSummary': {'Count': 0},
                  'MemorySummary': {'TotalSystemMemoryGiB': 0}}
        n['driver_info']['redfish_system_id'] = '/redfish/v1/Systems/demo'
        with patch.object(inv, 'Reader') as cls, patch.object(inv, 'collect') as read_parts:
            cls.return_value.return_value = system
            delta = inv.snapshot(n, '192.0.2.8', None)
            self.assertEqual(delta['collection_status'], 'waiting_for_power')
            read_parts.assert_not_called()
            inv.write_verified(API(n), deepcopy(n), delta)
            hw = inv.rf.inventory(n)
            for k, v in old.items():
                self.assertEqual(hw[k], v)
            now = datetime.now(timezone.utc).timestamp()
            self.assertFalse(inv.due(hw, now, inv.INTERVAL, 'power off'))
            self.assertTrue(inv.due(hw, now, inv.INTERVAL, 'power on'))
            system['PowerState'] = 'On'
            with self.assertRaises(ValueError):
                inv.snapshot(n, '192.0.2.8', None)

    def test_only_explicit_unavailable_raid_can_degrade(self):
        reader = parts.Reader.__new__(parts.Reader)
        reader.conn, reader.cache, reader.headers, reader.ip = Mock(), {}, {}, '192.0.2.9'
        resp = reader.conn.request.return_value
        resp.status = 500
        resp.data = b'{"error":"There are no RAID Controller Available"}'
        with self.assertRaises(parts.ControllerUnavailable):
            reader('/redfish/v1/Systems/sys/Storage/controller')
        resp.data = b'{"error":"another error"}'
        with patch.object(parts.time, 'sleep'), self.assertRaises(ValueError):
            reader('/redfish/v1/Systems/sys/Storage/controller')
