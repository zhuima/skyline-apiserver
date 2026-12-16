import json
import unittest
import collector as c

NODE='11111111-2222-3333-4444-555555555555'
STAMP='2026-12-14T08:13:16+00:00'
SECRET='example-hidden-text'

def log(msg,level='INFO',module='ironic.conductor.task_manager'):
    return c.parse_journal(dict(_SYSTEMD_UNIT='ironic.service',__REALTIME_TIMESTAMP='1797236400000000',
           MESSAGE=f'2026-12-14 08:13:16.184 123 {level} {module} [None req-{NODE} dummy -] {msg}'))

class TimelineTests(unittest.TestCase):
    def test_api(self):
        e=log(f'10.0.0.1 - PUT /v1/nodes/{NODE}/states/provision?key={SECRET} - 202 (44.24ms)',module='ironic.api')
        self.assertIn('HTTP 202',e['message'])
        self.assertEqual(NODE,e['node'])
        self.assertEqual('req-'+NODE,e['request_id'])
        self.assertNotIn(SECRET,json.dumps(e))
    def test_inspection(self):
        e=log(f'Node {NODE} moved to provision state "inspect wait" from state "inspecting"')
        self.assertIn('IPA',e['message'])
        e=log(f'Inspection for {NODE} failed. Timeout reached while inspecting the node. {SECRET}','ERROR')
        self.assertEqual('error',e['level'])
        self.assertNotIn(SECRET,json.dumps(e))
    def test_no_arbitrary_lines(self):
        self.assertIsNone(log(SECRET,'DEBUG'))
        self.assertNotIn(SECRET,json.dumps(log('password='+SECRET,'ERROR')))
    def test_no_poll_or_events(self):
        for path in ('v1/nodes/detail','site-events'):
            self.assertIsNone(c.parse_console(f'{STAMP} GET /api/openstack/regionone/ironic/{path} 200 0.123'))
    def test_error(self):
        e=c.parse_console(f'{STAMP} GET /api/openstack/regionone/ironic/v1/nodes/detail 502 0.091')
        self.assertEqual('error',e['level'])
        self.assertIn('502',e['message'])
    def test_http(self):
        e=c.parse_http(f'10.0.0.1 - - [14/Dec/2026:08:13:16 +0000] "GET /images/boot.img?param={SECRET} HTTP/1.1" 404 24')
        self.assertIn('404',e['message'])
        self.assertNotIn(SECRET,json.dumps(e))
    def test_heartbeat(self):
        e=log(f'10.0.0.1 - POST /v1/heartbeat/{NODE}?auth={SECRET} - 202 (34.00ms)',module='ironic.api')
        self.assertIn('IPA',e['source'])
        self.assertNotIn(SECRET,json.dumps(e))
if __name__=='__main__':
    unittest.main()
