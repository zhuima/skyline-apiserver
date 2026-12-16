import subprocess
import unittest
from unittest.mock import patch

import ipmi_health


IP = '198.51.100.12'
CREDS = {'username': 'ExampleUser', 'password': 'p@ss;never print'}
FIELD_SAMPLE = """PSU0_VIN        | 2Ah | ns | 10.0 | Disabled
PSU1_VIN        | 2Bh | ns | 10.1 | Disabled
PSU2_VIN        | 2Ch | ok | 10.2 | 232 Volts
PSU3_VIN        | 2Dh | ok | 10.3 | 232 Volts
PSU0_POUT       | 40h | ns | 10.0 | Disabled
PSU1_POUT       | 41h | ns | 10.1 | Disabled
PSU2_POUT       | 42h | ok | 10.2 | 156 Watts
PSU3_POUT       | 43h | ok | 10.3 | 168 Watts
PSU0_Status     | 87h | ok | 10.0 |
PSU1_Status     | 88h | ok | 10.1 |
PSU2_Status     | 89h | ok | 10.2 | Presence detected
PSU3_Status     | 8Ah | ok | 10.3 | Presence detected
PSU_Mismatch    | 8Bh | ok | 10.0 |
PSU_Redundant   | 8Ch | ok | 10.0 | Redundancy Lost
Sys_Health      | C8h | ok | 7.0  | Transition to Critical from less severe
"""
EXPECTED = {'redundancy': 'lost', 'system': 'critical', 'mismatch': 'not_asserted',
            'present_slots': [2, 3], 'disabled_slots': [0, 1]}


class IPMIHealthTests(unittest.TestCase):
    def test_field_sample_uses_discrete_reading_even_when_validity_is_ok(self):
        self.assertEqual(ipmi_health.parse_sdr(FIELD_SAMPLE), EXPECTED)

    def test_restored_degraded_and_mismatch_states(self):
        sample = FIELD_SAMPLE.replace('Redundancy Lost', 'Fully Redundant').replace(
            'Transition to Critical from less severe', 'Transition to OK').replace(
            '8Bh | ok | 10.0 |', '8Bh | ok | 10.0 | Power Supply Configuration error Occured')
        self.assertEqual(ipmi_health.parse_sdr(sample),
                         {**EXPECTED, 'redundancy': 'restored', 'system': 'ok', 'mismatch': 'asserted'})
        sample = sample.replace('Fully Redundant', 'Redundancy Degraded from Fully Redundant')
        self.assertEqual(ipmi_health.parse_sdr(sample)['redundancy'], 'degraded')

    def test_unavailable_wrong_id_and_unconfirmed_slots(self):
        sample = """PSU_Redundant | 8Ah | ok | 10.0 | Redundancy Lost
Sys_Health | C8h | ok | 7.0 |
PSU_Mismatch | 8Bh | ns | 10.0 |
PSU0_Status | 87h | ok | 10.0 |
PSU0_VIN | 2Ah | ns | 10.0 | Disabled
PSU2_Status | 89h | ok | 10.2 | Presence not detected
"""
        self.assertEqual(ipmi_health.parse_sdr(sample),
                         {'redundancy': 'unknown', 'system': 'unknown', 'mismatch': 'unknown',
                          'present_slots': [], 'disabled_slots': []})

    def test_conflicting_readings_do_not_claim_health(self):
        sample = FIELD_SAMPLE + 'PSU_Redundant | 8Ch | ok | 10.0 | Fully Redundant\n'
        self.assertEqual(ipmi_health.parse_sdr(sample)['redundancy'], 'unknown')

    @patch('ipmi_health.subprocess.run')
    def test_fetch_executes_only_approved_read_and_password_is_only_in_env(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, stdout=FIELD_SAMPLE.encode())
        self.assertEqual(ipmi_health.fetch(IP, CREDS), EXPECTED)
        run.assert_called_once()
        command = run.call_args.args[0]
        options = run.call_args.kwargs
        self.assertEqual(command, ['/usr/bin/ipmitool', '-I', 'lanplus', '-H', IP,
                                   '-U', CREDS['username'], '-E', '-N', '2', '-R', '1',
                                   'sdr', 'elist', 'all'])
        self.assertNotIn(CREDS['password'], command)
        self.assertEqual(options['env']['IPMI_PASSWORD'], CREDS['password'])
        self.assertEqual(options['timeout'], 80)
        self.assertFalse(options.get('shell', False))
        self.assertEqual(options['stderr'], subprocess.DEVNULL)

    @patch('ipmi_health.subprocess.run')
    def test_unapproved_or_invalid_credentials_never_spawn_process(self, run):
        for ip, creds in (('198.51.100.11', CREDS), ('198.51.100.12; echo', CREDS),
                          (IP, {'username': '-E', 'password': 'x'}),
                          (IP, {'username': 'ExampleUser', 'password': 'a\x00b'})):
            with self.subTest(ip=ip):
                with self.assertRaises(ipmi_health.IPMIHealthError):
                    ipmi_health.fetch(ip, creds)
        run.assert_not_called()

    @patch('ipmi_health.subprocess.run')
    def test_query_errors_do_not_expose_raw_details_or_exception_context(self, run):
        run.side_effect = subprocess.TimeoutExpired(['internal-user'], 80, output=b'internal-password')
        with self.assertRaisesRegex(ipmi_health.IPMIHealthError, '^IPMI health query timed out$') as error:
            ipmi_health.fetch(IP, CREDS)
        self.assertIsNone(error.exception.__context__)
        run.side_effect = None
        run.return_value = subprocess.CompletedProcess([], 2, stdout=b'internal response text')
        with self.assertRaisesRegex(ipmi_health.IPMIHealthError, '^IPMI health query failed$'):
            ipmi_health.fetch(IP, CREDS)
        run.return_value = subprocess.CompletedProcess([], 0, stdout=b'')
        with self.assertRaisesRegex(ipmi_health.IPMIHealthError, '^IPMI health response is invalid$'):
            ipmi_health.fetch(IP, CREDS)


if __name__ == '__main__':
    unittest.main()
