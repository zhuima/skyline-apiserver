import json
import re
import unittest
from unittest.mock import patch

import collector


NODE = '11111111-2222-4333-8444-555555555555'
OTHER = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
REQUEST = 'req-99999999-8888-4777-8666-555555555555'
MARKER = 'fixture-sensitive-value'


def record(module, message, severity='INFO'):
    return {
        '_SYSTEMD_UNIT': 'ironic.service',
        '__REALTIME_TIMESTAMP': '1760000000000000',
        'MESSAGE': f'2026-12-15 04:53:31.551 1 {severity} {module} [{REQUEST}] {message}',
    }


class DeploymentEventsTest(unittest.TestCase):
    def parsed(self, message, module='ironic.conductor.deployments', severity='INFO'):
        result = collector.parse_journal(record(module, message, severity))
        self.assertNotIn(MARKER, json.dumps(result))
        return result

    def test_soft_power_off_fallback(self):
        result = self.parsed(f'Failed to soft power off node {NODE} in at least 30 seconds. '
                             f'Forcing hard power off and proceeding.: {MARKER}',
                             'ironic.drivers.modules.agent', 'WARNING')
        self.assertEqual((result['node'], result['message'], result['level']),
                         (NODE, '软关机超时，转为强制关机', 'warn'))

    def test_locked_heartbeat_requires_agreement_on_node(self):
        message = f'Node {NODE} is currently locked, skipping heartbeat processing (will retry on the next heartbeat)'
        suffix = ': ironic.common.exception.NodeLocked: Node {} is locked by host ' + MARKER
        result = self.parsed(message + suffix.format(NODE), 'ironic.drivers.modules.agent_base', 'WARNING')
        self.assertEqual((result['node'], result['message'], result['source']),
                         (NODE, '节点忙，已跳过本次部署代理心跳', 'IPA'))
        self.assertIsNone(self.parsed(message + suffix.format(OTHER),
                                     'ironic.drivers.modules.agent_base', 'WARNING'))

    def test_api_heartbeat_uses_route_node_only(self):
        result = self.parsed(f'controller - POST /v1/heartbeat/{NODE}?claim={OTHER}&value={MARKER} - 202 (10.0ms)',
                             'ironic.api')
        self.assertEqual((result['node'], result['message'], result['request_id']),
                         (NODE, '收到部署代理心跳', REQUEST))
        self.assertIsNone(self.parsed(f'controller - POST /v1/heartbeat/bad?node={NODE} - 202 (10.0ms)', 'ironic.api'))

    def test_completed_step_uses_whitelist_and_keeps_message(self):
        result = self.parsed(f"Node {NODE} finished deploy step {{'step': 'prepare_instance_boot', "
                             f"'args': {{'step': 'erase_devices', 'credential': '{MARKER}'}}}}")
        self.assertEqual((result['node'], result['message'], result['detail']),
                         (NODE, '准备从系统盘启动', '部署步骤已完成。'))
        result = self.parsed(f"Node {NODE} finished deploy step {{'step': '{MARKER}', 'args': {{'step': 'erase_devices'}}}}")
        self.assertEqual(result['message'], '执行装机步骤')
        self.assertIsNone(self.parsed(f"Finished deploy step with unrelated identifier {OTHER}"))

    def test_debug_selection_matches_only_allowlisted_queries(self):
        refresh = record('ironic.drivers.modules.agent_base',
                         f'Refreshing agent deploy step cache for node {NODE}. {MARKER}', 'DEBUG')
        finished = record('ironic.drivers.modules.agent_base',
                          f'Refreshed agent deploy step cache for node {NODE}. {MARKER}', 'DEBUG')
        listing = record('ironic.conductor.steps', f'List of the deploy steps for node {NODE}: {MARKER}', 'DEBUG')
        unrelated = record('ironic.drivers.modules.agent_base', f'Unrelated debug event for node {OTHER}', 'DEBUG')
        with patch.object(collector.subprocess, 'Popen') as launch:
            collector.follow()
        args = launch.call_args.args[0]
        grep = re.compile(args[args.index('--grep') + 1])
        for item, label in ((refresh, '正在查询部署步骤'), (finished, '部署步骤查询完成'), (listing, '已整理可用部署步骤')):
            self.assertTrue(grep.search(item['MESSAGE']))
            result = collector.parse_journal(item)
            self.assertEqual((result['node'], result['message']), (NODE, label))
            self.assertNotIn(MARKER, json.dumps(result))
        self.assertFalse(grep.search(unrelated['MESSAGE']))
        self.assertIsNone(collector.parse_journal(unrelated))

    def test_existing_transition_label(self):
        result = self.parsed(f'Node {NODE} moved to provision state "active" from state "deploying"')
        self.assertEqual((result['node'], result['message']), (NODE, '部署完成'))


if __name__ == '__main__':
    unittest.main()
