import json
import unittest
from unittest.mock import patch, Mock

import bmc_events as events
import diagnosis
import health_sample

IP = '198.51.100.12'
NODE = events.TARGETS[IP]
T = '2026-12-14T09:30:00+00:00'
HEALTH = {'Health': 'OK', 'State': 'Enabled'}


class DiagnosticTests(unittest.TestCase):
    def test_conflict_described_without_calling_any_supply_broken(self):
        def get(path):
            if path.endswith('/1'):
                return {'Status': {'Health': 'Critical'}}
            if path.endswith('Thermal'):
                return {'Temperatures': [{'Status': HEALTH}, {'Status': {**HEALTH, 'State': 'Disabled'}}]}
            return {'PowerSupplies': [{'Name': 'Power Supply ' + str(i),
                     'Status': {**HEALTH, 'State': 'Enabled' if i > 2 else 'Disabled'}} for i in range(1,5)],
                    'Redundancy': [{'Status': HEALTH, 'Mode': 'Sparing', 'MinNumNeeded': 4}]}
        rf = health_sample.sample(get)
        row = diagnosis.compose(NODE, rf, {'redundancy': 'lost','system':'critical','mismatch':'not_asserted'},
                                T, T, [], None, T)
        self.assertEqual(row['message'], '电源冗余丢失')
        for s in ('2 / 4 启用','3、4 号','1、2 号','MinNumNeeded = 4','读数不一致','PSU_Mismatch 未触发',
                  'Redundancy Lost','温度探头 1/1 正常','12-14 17:30:00'):
            self.assertIn(s, row['detail'])

    def test_failed_live_reads_do_not_replay_a_previous_alarm(self):
        with patch('ipmi_health.fetch',side_effect=RuntimeError('sensitive')):
            row = diagnosis.read(NODE, IP, {'credentials':lambda ip:{}},
                                 Mock(side_effect=TimeoutError('sensitive')), '读取失败', T)
        self.assertNotIn('sensitive', str(row))
        self.assertNotIn('冗余丢失', str(row))
        self.assertIn('IPMI 读取失败', row['detail'])
        self.assertIn('Redfish power 超时', row['detail'])
        self.assertIn('上次成功 12-14 17:30:00',row['detail'])
        self.assertEqual(row['level'], 'warn')

    def test_idl_failure_keeps_only_last_approved_history(self):
        helpers = {'secure_file':lambda _:json.dumps([{'bmc':IP, 'name':NODE}])}
        history = events.normalize({'Message':'PSU_Redundant Redundancy Lost - Assert',
                                    'Severity':'Critical','Created':T},NODE)
        self.assertIn('冗余丢失',history['message'])
        previous = {'last_idl':{NODE:T}, 'events':[history, diagnosis.unavailable(NODE)]}
        diag = Mock(return_value=diagnosis.unavailable(NODE))
        snap = events.collect(helpers, previous, fetch=Mock(side_effect=TimeoutError('sensitive')), diagnose=diag)
        self.assertEqual(len(snap['events']), 2)
        self.assertEqual(snap['last_idl'], {NODE:T})
        self.assertEqual(diag.call_count,1)
        self.assertIn('超时',diag.call_args.args[-2])
        self.assertNotIn('sensitive', str(snap))

    def test_nonallowlisted_resources_blocked(self):
        helpers = {'credentials':lambda _: {'fingerprint_sha256':'0'*64}, 'safe_path':lambda path,ip:path}
        with patch.dict('sys.modules',{'urllib3':Mock()}):
            with self.assertRaises(ValueError):
                events.fetch_resource(IP, helpers, '/redfish/v1/Managers/1/Other')


if __name__ == '__main__':
    unittest.main()
