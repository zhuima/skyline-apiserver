"""Offline checks with synthetic input only. No private keys or network required."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, mock_open
import subprocess
import boot_check
import verify_delivery as app
from collector import boot_records, event


class Delivery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.uid = next(iter(app.TARGETS))
        self.ip, self.sn = app.TARGETS[self.uid]
        self.done = event(200.123, 'Ironic', '', self.uid, detail='deploying → active')
        self.report = self.root / (self.uid + '.json')
        self.profile = self.root / 'approval.json'
        self.profile.write_text(json.dumps({'deployment_time': self.done['time'],
                                            'username':'skyline-check'}))
        for p in (patch.object(app, 'FEED', self.root / 'events.json'),
                  patch.object(app, 'REPORTS', self.root),
                  patch.object(app.time, 'time', return_value=300)):
            p.start()
            self.addCleanup(p.stop)
        self.feed()
        self.facts = dict(serial=self.sn, times=dict(zip(app.STEPS, range(205, 230, 5))),
                          first_boot=True, cloud_init='done', datasource='configdrive',
                          verified=-1, other='ignored')

    def feed(self, rows=None, at=299):
        app.FEED.write_text(json.dumps(dict(generated_at=event(at, '', '')['time'],
                                             events=rows or [self.done])))

    def verify(self):
        return app.verify(self.uid, self.root)

    def test_scoped_report_and_no_repeat(self):
        with patch.object(app, 'observe', return_value=self.facts) as check:
            self.assertEqual(self.verify(), 'verified')
            self.assertEqual(self.verify(), 'already verified')
            check.assert_called_once_with(self.ip, 'skyline-check', self.root)
        data = json.loads(self.report.read_bytes())
        self.assertEqual(data['verified'], 300)
        self.assertEqual(data['deployment_time'], self.done['time'])
        self.assertFalse({'serial','other','username'} & data.keys())
        self.assertEqual(self.report.stat().st_mode & 0o777, 0o640)
        rows = list(boot_records([self.done], managed=self.root))
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(row['detail'].startswith('管控端自动核验') for row in rows))

    def test_reject_stale_no_matching_or_superseded(self):
        with patch.object(app, 'observe') as check:
            for rows, at in (([self.done], 201), ([dict(self.done, node='other')], 299),
                             ([dict(self.done, time=event(200.12, '', '')['time'])], 299),
                             ([dict(self.done, detail='active → deploying'), self.done], 299)):
                self.feed(rows, at)
                self.assertEqual(self.verify(), 'no matching deployment')
            self.feed(at=3000)
            with patch.object(app.time, 'time', return_value=3001):
                self.assertEqual(self.verify(), 'no matching deployment')
            check.assert_not_called()
        self.assertFalse(self.report.exists())

    def test_race_or_serial_mismatch(self):
        def redeploy(*args):
            self.feed([event(290, 'Ironic', '', self.uid, detail='active → deploying'), self.done])
            return self.facts
        with patch.object(app, 'observe', side_effect=[dict(self.facts, serial='other')]):
            self.assertEqual(self.verify(), 'identity or deployment mismatch')
        with patch.object(app, 'observe', side_effect=redeploy):
            self.assertEqual(self.verify(), 'identity or deployment mismatch')
        self.assertFalse(self.report.exists())

    def test_fail_closed_missing_auth_or_invalid_user(self):
        with patch.object(app.subprocess, 'run') as ssh:
            for user in ('root', '-O', 'a@host', 'no spaces', 'ubuntu', 'skyline-check'):
                with self.assertRaises((ValueError, FileNotFoundError)):
                    app.observe(self.ip, user, self.root)
            self.profile.unlink()
            with self.assertRaises(FileNotFoundError):
                self.verify()
            ssh.assert_not_called()
        self.assertFalse(self.report.exists())

    def test_failed_or_replayed_initialization(self):
        results = [dict(self.facts, first_boot=False), dict(self.facts, cloud_init='error'),
                   dict(self.facts, datasource='nocloud')]
        for invalid in [True, 123, 350, 203, '200']:
            results.append(dict(self.facts, times=dict(self.facts['times'], finished=invalid)))
        for data in results:
            with patch.object(app, 'observe', return_value=data):
                self.assertEqual(self.verify(), 'incomplete first boot')
        self.assertFalse(self.report.exists())

    def test_no_default_keys_no_password_and_real_publickey_auth_required(self):
        (self.root / 'known_hosts').write_text(self.ip+' ssh-ed25519 '+'A'*68)
        (self.root / 'identity').touch(mode=0o400)
        auth = b'Authenticated to local ([127.0.0.1]:22) using "publickey".\r\n'
        def ssh(cmd, **opts):
            self.assertIn('-oIdentityAgent=none', cmd)
            self.assertIn('-oStrictHostKeyChecking=yes', cmd)
            self.assertIn('-oIdentitiesOnly=yes', cmd)
            self.assertIn('-oPasswordAuthentication=no', cmd)
            self.assertNotIn('SSH_AUTH_SOCK', opts['env'])
            self.assertEqual(cmd[-2], 'skyline-check@'+self.ip)
            self.assertEqual(cmd[-1], '/usr/bin/cat /var/lib/skyline-acceptance/first-boot.json')
            self.assertEqual(opts['stdin'], subprocess.DEVNULL)
            self.assertEqual(cmd[cmd.index('-i')+1], str(self.root / 'identity'))
            opts['stdout'].write(json.dumps(self.facts).encode())
            self.assertEqual(opts['stderr'], subprocess.DEVNULL)
            Path(cmd[cmd.index('-E')+1]).write_bytes(auth)
        with patch.object(app.subprocess, 'run', side_effect=ssh):
            self.assertEqual(self.verify(), 'verified')
            auth = auth.replace(b'publickey', b'none')
            with self.assertRaises(ValueError):
                app.observe(self.ip, 'skyline-check', self.root)
            (self.root / 'known_hosts').write_text('* ssh-ed25519 '+'A'*68)
            with self.assertRaises(ValueError):
                app.observe(self.ip, 'skyline-check', self.root)

    def test_helper_validates_status_datasource_and_stages(self):
        lines = []
        for i, stage in enumerate(app.STEPS):
            name = 'finished' if i == 4 else "running '"+stage+"'"
            lines.append(f'Cloud-init v. 24.2 {name} at Tue, 15 Dec 2026 05:01:{10+i} +0000.\n')
        for status, source, repeat in (({'status':'done'},'configdrive',1),
                                       ({'status':'done'},'configdrive',2),
                                       ({'status':'done','errors':['x']},'configdrive',1),
                                       ({'status':'done','recoverable_errors':{'x':1}},'configdrive',1),
                                       ({'status':'done'},'nocloud',1), ({'status':'running'},'configdrive',1)):
            with patch.object(subprocess, 'check_output', side_effect=[json.dumps(status), source]), \
                 patch.object(Path, 'open', mock_open(read_data=''.join(lines)*repeat)), \
                 patch.object(Path, 'read_text', return_value=self.sn):
                if status == {'status':'done'} and source=='configdrive':
                    result = boot_check.export()
                    self.assertEqual(result['first_boot'], repeat==1)
                    self.assertEqual(tuple(result['times']), app.STEPS)
                else:
                    with self.assertRaises(ValueError):
                        boot_check.export()
