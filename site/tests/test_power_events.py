import json
import re
import unittest
from unittest.mock import patch

import collector


IP = '198.51.100.13'
NODE = '10000000-0000-4000-8000-000000000003'
OTHER = '11111111-2222-4333-8444-555555555555'
REQUEST = 'req-99999999-8888-4777-8666-555555555555'
WORKER = 'req-aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
MARKER = 'fixture-sensitive-value'
RESET = f'https://{IP}/redfish/v1/Systems/1/Actions/ComputerSystem.Reset'
SUFFIX = ' _op /opt/site-packages/sushy/connector.py:177'
SUSHY = 'sushy.connector'
MANAGER = 'ironic.conductor.manager'
UTILS = 'ironic.conductor.utils'
DRIVER = 'ironic.drivers.modules.redfish.power'
RPC = (f'RPC change_node_power_state called for node {NODE}. The desired new state is '
       'soft rebooting. change_node_power_state /opt/ironic/conductor/manager.py:342')


def sent(reset='GracefulRestart'):
    return (f"HTTP request: POST {RESET}; headers: {{'fake': '{MARKER}', 'node': '{OTHER}'}}; "
            f"body: {{'ResetType': '{reset}'}}; blocking: False; timeout: None; "
            f"session arguments: {{'dummy': '{MARKER}'}};" + SUFFIX)


def response(status=200):
    return f'HTTP response for POST {RESET}: status code: {status}' + SUFFIX


class PowerEventsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.object(collector.subprocess, 'Popen') as launch:
            collector.follow()
        args = launch.call_args.args[0]
        cls.grep = re.compile(args[args.index('--grep') + 1])

    def parse(self, module, message, severity='DEBUG', req=WORKER, selected=True):
        row = {
            '_SYSTEMD_UNIT': 'ironic.service',
            '__REALTIME_TIMESTAMP': '1760000000000000',
            'MESSAGE': f'2026-12-16 02:41:06.508 1234 {severity} {module} [None {req} - - - - - -] {message}',
        }
        self.assertEqual(bool(self.grep.search(row['MESSAGE'])), selected)
        event = collector.parse_journal(row)
        data = json.dumps(event)
        for forbidden in (MARKER, OTHER, IP, 'headers:', 'session arguments', '/opt/'):
            self.assertNotIn(forbidden, data)
        if event and event.get('power_phase'):
            self.assertEqual(event['node'], NODE)
            self.assertEqual(event['request_id'], req)
            self.assertEqual(event['time'], '2025-10-09T08:53:20.000+00:00')
            self.assertEqual(set(event), {'node', 'request_id', 'time', 'source', 'message',
                                           'detail', 'level', 'power_phase', 'power_action'})
        return event

    def test_complete_soft_reboot_sequence(self):
        rows = [
            self.parse(MANAGER, RPC, req=REQUEST),
            self.parse('ironic.api', f'local - PUT /v1/nodes/{NODE}/states/power - 202 (84.92ms)',
                       'INFO', REQUEST),
            self.parse(SUSHY, sent()),
            self.parse(SUSHY, response()),
            self.parse(UTILS, f'Successfully set node {NODE} power state to power on by soft rebooting.', 'INFO'),
        ]
        self.assertEqual([e['power_phase'] for e in rows],
                         ['request', 'accepted', 'sent', 'ack', 'success'])
        self.assertEqual([e['power_action'] for e in rows],
                         ['soft rebooting', '', 'soft rebooting', '', 'soft rebooting'])
        self.assertEqual(rows[-1]['message'], '电源操作成功 · 正常重启')
        self.assertIn('GracefulRestart', rows[2]['detail'])
        self.assertIn('HTTP 200', rows[3]['message'])

    def test_api_only_node_put_and_final_status(self):
        path = f'/v1/nodes/{NODE}/states/power'
        for status in (409, 500):
            e = self.parse('ironic.api', f'local - PUT {path}?node={OTHER}&a={MARKER} - {status} (90ms)', 'INFO')
            self.assertEqual(e['power_phase'], 'rejected')
            self.assertEqual(e['power_action'], '')
        for method, route, status in (
                ('PUT', path, 200), ('GET', path, 409), ('POST', path, 500),
                ('PUT', path.replace('nodes', 'ports'), 409),
                ('PUT', path.replace(NODE, 'unknown') + '?node=' + NODE, 409),
                ('GET', path.replace('states/power', 'management/boot_device'), 409)):
            e = self.parse('ironic.api', f'local - {method} {route} - {status} (44ms)', 'INFO')
            self.assertNotIn('power_phase', e or {})
        duplicate = collector.parse_console(
            f'2026-12-16T02:41:06+00:00 PUT /api/openstack/regionone/ironic{path} 202 0.1')
        self.assertNotIn('power_phase', duplicate)

    def test_sushy_grep_and_parser_reject_other_destinations(self):
        for line in (sent(), response()):
            for other in (line.replace('POST', 'GET'), line.replace(IP, '198.51.100.11'),
                          line.replace(IP, IP + '.example.org'), line.replace(IP, IP + ':444'),
                          line.replace('https://', 'http://'), line.replace('/1/', '/2/'),
                          line.replace('ComputerSystem.Reset', 'ComputerSystem.ResetOther'),
                          line.replace(RESET, RESET + '?node=' + NODE),
                          line.replace(RESET, 'https://' + IP + '/redfish/v1/SessionService')):
                self.assertIsNone(self.parse(SUSHY, other, selected=False))
        self.assertIsNone(self.parse(SUSHY, 'unrelated debug line ' + sent(), selected=False))
        self.assertIsNone(self.parse(MANAGER, f'Unrelated activity {NODE}', selected=False))

    def test_no_reset_inference_from_untrusted_text_or_headers(self):
        for line in (sent('Unknown'), sent().replace('ResetType', 'Other'),
                     sent().replace("'fake'", "'ResetType'").replace(MARKER, 'GracefulRestart')
                           .replace('body: {', "body: {'dummy': 1, "),
                     sent().replace('body:', 'body: {}; fake:'),
                     sent().replace('GracefulRestart', "GracefulRestart', 'dummy': 'ignored"),
                     response(301), response(200) + ' injected content'):
            self.assertIsNone(self.parse(SUSHY, line))
        self.assertIsNone(self.parse(MANAGER, RPC.replace('soft rebooting', 'unknown')))

    def test_hard_reboot_can_emit_two_distinct_reset_types(self):
        for reset in ('On', 'ForceOff'):
            e = self.parse(SUSHY, sent(reset))
            self.assertEqual(e['power_action'], '')
            self.assertIn(reset, e['detail'])
        for reset, expected in (('GracefulShutdown', 'soft power off'), ('ForceRestart', 'rebooting')):
            self.assertEqual(self.parse(SUSHY, sent(reset))['power_action'], expected)

    def test_deployment_labels_and_actions(self):
        for target, action, label in (('power on', 'power on', '开机'),
                                      ('power off', 'power off', '关机'),
                                      ('power off', 'soft power off', '关机'),
                                      ('power on', 'rebooting', '强制重启')):
            e = self.parse(UTILS, f'Successfully set node {NODE} power state to {target} by {action}.', 'INFO')
            self.assertEqual(e['message'], '电源操作成功 · ' + label)
            self.assertEqual(e['power_action'], action)
        done = f'Successfully set node {NODE} power state to power on by soft rebooting.'
        self.assertIsNone(self.parse('ironic.another', done, 'INFO'))
        self.assertIsNone(self.parse(UTILS, 'quoted: ' + done, 'INFO'))
        self.assertIsNone(self.parse(UTILS, done.replace('power on', 'power off'), 'INFO'))
        self.assertIsNone(self.parse(UTILS, done.replace('soft rebooting', 'other'), 'INFO'))

    def test_conflict_retry_or_warning_is_not_a_terminal_failure(self):
        warning = self.parse(DRIVER, f'Node {NODE}: BMC rejected power-on with 409 '
                             '(ActionParameterValueConflict); retry 1 of 3 after the BMC settles.', 'WARNING')
        already = self.parse(DRIVER, f'Node {NODE} power operation (soft rebooting) failed with HTTP 409, '
                             f'but node is already in the expected final state (power on). '
                             f'Treating as successful. Error was: {MARKER}', 'INFO')
        for e in (warning, already, self.parse(SUSHY, response(409)), self.parse(SUSHY, response(503))):
            self.assertEqual((e['power_phase'], e['level']), ('warning', 'warn'))
        lock = self.parse(UTILS, f'Error updating health status for node {NODE}: NodeLocked: {MARKER}', 'WARNING')
        self.assertNotIn('power_phase', lock)
        fallback = self.parse('ironic.drivers.modules.agent', f'Failed to soft power off node {NODE} '
                              'in at least 30 seconds. Forcing hard power off and proceeding.', 'WARNING')
        self.assertNotIn('power_phase', fallback)

    def test_explicit_driver_failures_and_power_timeout(self):
        for line, action in (
                (f'Setting power state to soft rebooting failed for node {NODE}. Error: {MARKER}', 'soft rebooting'),
                (f'Reboot failed for node {NODE} when setting power state to power on. Error: {MARKER}', 'rebooting')):
            e = self.parse(DRIVER, line, 'ERROR')
            self.assertEqual((e['power_phase'], e['power_action'], e['level']), ('failed', action, 'error'))
        e = self.parse(UTILS, f'Timed out after 120 secs waiting for power on on node {NODE}.', 'ERROR')
        self.assertEqual((e['power_phase'], e['power_action'], e['level']), ('failed', '', 'error'))


if __name__ == '__main__':
    unittest.main()
