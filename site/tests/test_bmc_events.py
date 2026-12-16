import json
import ssl
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import bmc_events as events


IP = '198.51.100.12'
NODE = events.TARGETS[IP]
PIN = 'a' * 64


def event(message='PSU_Mismatch some vendor text - Assert', created='2026-12-14T02:40:47+08:00'):
    return {'Message': message, 'Created': created, 'Severity': 'Critical'}


class EventTests(unittest.TestCase):
    def test_exact_target_identity(self):
        config = [{'bmc': ip, 'name': node} for ip, node in events.TARGETS.items()]
        self.assertEqual(events.authorized_targets(config), set(events.TARGETS))
        invalid = [
            [{'bmc': IP, 'name': 'unexpected'}],
            [IP],
            [config[0], config[0]],
            [config[0], IP],
            [config[0], {'bmc': '198.51.100.91', 'name': NODE}],
        ]
        for sample in invalid:
            with self.subTest(sample=sample):
                self.assertNotIn(IP, events.authorized_targets(sample))

    def test_message_is_fixed_and_time_has_timezone(self):
        value = events.normalize(event('PSU_Mismatch private text - Assert'), NODE)
        self.assertEqual(value['time'], '2026-12-14T02:40:47+08:00')
        self.assertEqual(value['level'], 'error')
        self.assertEqual(value['message'], 'PSU_Mismatch · 电源配置异常')
        self.assertEqual(value['detail'], '事件条件触发')
        self.assertNotIn('private text', json.dumps(value, ensure_ascii=False))
        recovered = events.normalize(event('PSU_Mismatch private text - Deassert'), NODE)
        self.assertEqual(recovered['level'], 'info')
        self.assertEqual(recovered['detail'], '事件条件解除')
        self.assertIsNone(events.normalize(event(created='2026-12-14T02:40:47'), NODE))
        self.assertIsNone(events.normalize(event('login fake alarm - Assert'), NODE))

    def test_one_pinned_get_with_bounded_read(self):
        response = Mock(status=200)
        response.read.return_value = json.dumps({'Members': [event()]}).encode()
        pool = Mock()
        pool.request.return_value = response
        fake_urllib3 = SimpleNamespace(HTTPSConnectionPool=Mock(return_value=pool),
                                       Timeout=Mock(), make_headers=Mock(return_value={}))
        helpers = {'credentials': Mock(return_value={'username':'mock-user', 'password':'mock-secret',
                                                     'fingerprint_sha256':PIN}),
                   'safe_path': Mock(return_value=events.ENTRY_PATH)}
        with patch.dict(sys.modules, {'urllib3': fake_urllib3}):
            output = events.fetch_events(IP, helpers)
        self.assertEqual(len(output), 1)
        self.assertEqual(fake_urllib3.HTTPSConnectionPool.call_args.args, (IP,))
        self.assertEqual(fake_urllib3.HTTPSConnectionPool.call_args.kwargs['assert_fingerprint'], PIN)
        self.assertEqual(fake_urllib3.HTTPSConnectionPool.call_args.kwargs['cert_reqs'], ssl.CERT_NONE)
        fake_urllib3.Timeout.assert_called_once_with(connect=3, read=12)
        self.assertEqual(pool.request.call_args.args, ('GET', events.ENTRY_PATH))
        self.assertFalse(pool.request.call_args.kwargs['redirect'])
        self.assertFalse(pool.request.call_args.kwargs['retries'])
        self.assertEqual(pool.request.call_count, 1)
        response.read.assert_called_once_with(events.MAX_BODY + 1, decode_content=False)
        response.close.assert_called_once()
        pool.close.assert_called_once()

    def test_invalid_fingerprint_stops_before_connecting(self):
        fake_urllib3 = SimpleNamespace(HTTPSConnectionPool=Mock())
        helpers = {'credentials': Mock(return_value={'fingerprint_sha256':'invalid'}),
                   'safe_path': Mock(return_value=events.ENTRY_PATH)}
        with patch.dict(sys.modules, {'urllib3': fake_urllib3}), self.assertRaises(ValueError):
            events.fetch_events(IP, helpers)
        fake_urllib3.HTTPSConnectionPool.assert_not_called()

    def test_partial_failure_retains_only_safe_old_events(self):
        config = [{'bmc': ip, 'name': node} for ip, node in events.TARGETS.items()]
        valid = events.normalize(event(), NODE)
        previous = {'events': [valid, {**valid, 'message': 'untrusted text'},
                               {**valid, 'detail': 'untrusted text'},
                               {**valid, 'node': 'outside scope'}]}

        def fetch(ip, _helpers):
            if ip == IP:
                raise TimeoutError('secret not emitted')
            return [events.normalize(event('BIOS_Boot_Up - Assert'), events.TARGETS[ip])]

        helpers = {'secure_file': Mock(return_value=json.dumps(config))}
        sample = events.collect(helpers, previous, fetch=fetch)
        self.assertIn(NODE, sample['health'])
        self.assertIn('过期', sample['health'])
        serialized = json.dumps(sample, ensure_ascii=False)
        self.assertNotIn('untrusted text', serialized)
        self.assertNotIn('secret', serialized)
        self.assertEqual({row['node'] for row in sample['events']}, set(events.TARGETS.values()))
        healthy = events.collect(helpers, previous, fetch=lambda ip, _: [])
        self.assertEqual(healthy['events'], [])
        self.assertNotIn('health', healthy)

    def test_missing_target_configuration_prevents_fetch(self):
        fetch = Mock()
        sample = events.collect({}, {}, fetch=fetch)
        fetch.assert_not_called()
        self.assertIn('过期', sample['health'])
        self.assertEqual(sample['events'], [])


if __name__ == '__main__':
    unittest.main()
