"""Offline regression tests. No production config, login or hardware is used."""
import io
import json
import unittest
from http.client import RemoteDisconnected, IncompleteRead
from pathlib import Path
from unittest.mock import patch, Mock
from urllib.error import URLError, HTTPError
from urllib.request import Request

with patch.object(Path, 'read_text', return_value=json.dumps({
        'endpoint': 'http://127.0.0.1:10000', 'username': 'dummy',
        'password': 'dummy', 'admin_project_id': 'example'})):
    import relay


def reply(data=b'{"nodes":[]}'):
    response = io.BytesIO(data)
    response.code = 200
    return response


class TestListRetry(unittest.TestCase):
    def setUp(self):
        self.open = self.enter_patch(patch.object(relay.OPENER, 'open'))
        self.sleep = self.enter_patch(patch.object(relay.time, 'sleep'))
        self.log = Mock()

    def enter_patch(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def send(self, method='GET', path='/v1/nodes/detail'):
        req = Request(relay.UPSTREAM_URL + path + '?limit=10', method=method)
        return relay.fetch_upstream(req, path, self.log)

    def test_list_recovers_while_upstream_starts(self):
        self.open.side_effect = [URLError(ConnectionRefusedError()), RemoteDisconnected(),
                                 IncompleteRead(b''), reply()]
        response, result = self.send()
        self.assertEqual((200, b'{"nodes":[]}'), (response.code, result))
        self.assertEqual(self.open.call_count, 4)
        self.assertEqual(self.sleep.call_count, 3)

    def test_ports_and_head(self):
        self.open.side_effect = [ConnectionResetError(), reply(b'')]
        self.assertEqual(self.send('HEAD', '/v1/ports/detail/')[1], b'')
        self.assertEqual(self.open.call_count, 2)

    def test_timeout_not_retried(self):
        self.open.side_effect = URLError(TimeoutError())
        with self.assertRaises(URLError):
            self.send()
        self.sleep.assert_not_called()

    def test_http_status_is_not_rewritten(self):
        for status in (401, 403, 404, 409, 500, 503):
            self.open.side_effect = HTTPError('', status, 'test', {}, io.BytesIO(b'error'))
            resp, result = self.send()
            self.assertEqual((status, b'error'), (resp.code, result))
        self.sleep.assert_not_called()

    def test_no_write_retries(self):
        self.open.side_effect = ConnectionRefusedError()
        for method in ('POST', 'PATCH', 'PUT', 'DELETE'):
            with self.assertRaises(ConnectionRefusedError):
                self.send(method, '/v1/nodes')
        self.assertEqual(self.open.call_count, 4)
        self.sleep.assert_not_called()

    def test_no_repeated_device_calls(self):
        self.open.side_effect = RemoteDisconnected()
        with self.assertRaises(RemoteDisconnected):
            self.send('GET', '/v1/nodes/abc/management/boot_device')
        self.sleep.assert_not_called()

    def test_outage_stays_visible(self):
        self.open.side_effect = URLError(ConnectionRefusedError())
        with self.assertRaises(URLError):
            self.send()
        self.assertEqual(self.open.call_count, 6)
        self.assertEqual(self.sleep.call_count, 5)

    def test_no_new_retry_after_budget(self):
        self.open.side_effect = ConnectionResetError()
        with patch.object(relay.time, 'monotonic', side_effect=[100, 107]):
            with self.assertRaises(ConnectionResetError):
                self.send()
        self.sleep.assert_not_called()


if __name__ == '__main__':
    unittest.main()
