"""Offline checks for node binding, normal login and expiry. No device I/O."""
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from urllib.parse import parse_qs

with tempfile.TemporaryDirectory() as root:
    for number in ['91002','91003','91004']:
        Path(root, number).write_text(json.dumps({
            'username': 'demo', 'password': 'test-only-fake-value', 'fingerprint_sha256':'42'*32
        }))
    with patch.dict(os.environ, {'CREDENTIALS_DIRECTORY':root}), patch('threading.Thread.start'):
        import bridge as b


class Checks(unittest.TestCase):
    def setUp(self):
        b.SESSIONS.clear()
        b.TICKETS.clear()
        self.uid, self.other = list(b.NODES)[:2]
        self.origin = 'http://127.0.0.1:15880'
        self.env = {'REQUEST_METHOD':'POST','HTTP_SEC_FETCH_DEST':'document',
                    'HTTP_HOST':'bmc-91002.localhost:15880','HTTP_ORIGIN':self.origin,
                    'CONTENT_TYPE':'application/x-www-form-urlencoded'}
        self.input('ticket=test')
        self.ticket()

    def input(self, value):
        self.env.update({'wsgi.input':io.BytesIO(value.encode()),'CONTENT_LENGTH':str(len(value))})

    def ticket(self, ttl=20):
        b.TICKETS['test'] = (time.monotonic()+ttl, self.uid, self.origin, 'fake')

    def test_scoped_ticket(self):
        with self.assertRaises(b.Denied):
            b.begin(self.env,self.other,'')
        self.input('ticket=test')
        self.assertEqual(b.begin(self.env,self.uid,'')[0],200)
        self.input('ticket=test')
        with self.assertRaises(b.Denied):
            b.begin(self.env,self.uid,'')

    def test_expired_ticket(self):
        self.ticket(-1)
        with self.assertRaises(b.Denied):
            b.begin(self.env,self.uid,'')

    def test_wrong_origin(self):
        self.env['HTTP_ORIGIN']='http://localhost.invalid'
        with self.assertRaises(b.Denied):
            b.begin(self.env,self.uid,'')

    def test_cross_device_and_expired_cookie(self):
        s=b.SESSIONS['test']=b.Session(self.uid,'fake')
        self.env.update({'RAW_URI':'/','PATH_INFO':'/','REQUEST_METHOD':'GET','HTTP_SEC_FETCH_SITE':'same-origin'})
        with self.assertRaises(b.Denied):
            b.vendor(self.env,self.other,'test')
        s.expires=0
        with self.assertRaises(b.Denied):
            b.vendor(self.env,self.uid,'test')

    @patch.object(b.RELAY, 'request')
    def test_changed_device_or_permissions(self, relay):
        relay.return_value=Mock(status=403)
        with self.assertRaises(b.Denied):
            b.validate(self.uid, 'fake')
        node={'uuid':self.uid,'name':'examplelab-91002','driver':'redfish',
              'driver_info':{'redfish_address':'https://198.51.100.13'}}
        relay.return_value=Mock(status=200,data=json.dumps(node))
        with self.assertRaises(b.Denied):
            b.validate(self.uid, 'fake')

    @patch.object(b, 'validate')
    def test_substitution_only_on_pinned_session_endpoint(self, _):
        b.SESSIONS['test']=b.Session(self.uid,'fake')
        self.env.update({'HTTP_SEC_FETCH_SITE':'same-origin','HTTP_ORIGIN':'http://'+self.env['HTTP_HOST'],
                         'HTTP_X_AUTH_TOKEN':'not-forwarded','HTTP_COOKIE':'skyline=not-forwarded',
                         'RAW_URI':'/api/session?x=1','PATH_INFO':'/api/session'})
        fields='encrypt_flag=0&login_tag=challenge&password=SkylineLogin'
        with patch.object(b.CLIENTS[self.uid], 'request') as remote:
            response=Mock(status=200,data=b'{"ok":0,"CSRFToken":"fake"}')
            response.headers.getlist.return_value=[]
            response.headers.get.return_value='application/json'
            remote.return_value=response
            self.input(fields)
            with self.assertRaises(b.Denied):
                b.vendor(self.env,self.uid,'test')
            remote.assert_not_called()
            self.env['RAW_URI']='/api/session'
            self.input(fields)
            status,payload,_=b.vendor(self.env,self.uid,'test')
            self.assertEqual(status,200)
            self.assertNotIn(b'test-only-fake-value',payload)
            args=remote.call_args.kwargs
            self.assertEqual(parse_qs(args['body'].decode())['password'],['test-only-fake-value'])
            self.assertFalse(args['redirect'])
            self.assertNotIn('not-forwarded',str(args['headers']))
            self.input(fields)
            with self.assertRaises(b.Denied):
                b.vendor(self.env,self.uid,'test')
            remote.assert_called_once()


if __name__ == '__main__':
    unittest.main()
