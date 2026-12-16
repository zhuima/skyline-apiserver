"""Offline tests. Never call SSH or MariaDB."""
import datetime as dt
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import import_boot_journal as app

BOOT = ['1'*32, '2'*32]
T = 1797391084463
FACTS = [(T+8954, BOOT[0], app.DOWN, 1000000),
         (T+145377, BOOT[1], app.LISTEN, 14998),
         (T+147536, BOOT[1], app.MULTI, 17156)]


def event(phase, elapsed, req, action=''):
    at = T+elapsed
    source = {'accepted':'Ironic API', 'sent':'Redfish', 'ack':'Redfish'}.get(phase,'Ironic')
    data = dict(node=app.NODES[91003][0], power_phase=phase, power_action=action,
                source=source, message=phase, detail='', level='info',
                request_id='req-00000000-0000-0000-0000-%012d' % req,
                time=dt.datetime.fromtimestamp(at/1000, dt.timezone.utc).isoformat(timespec='milliseconds'))
    return at, app.encode(data)[0], data


def events():
    return [event('request',0,1,'soft rebooting'), event('accepted',64,1),
            event('sent',5167,2,'soft rebooting'), event('ack',5509,2),
            event('success',8164,2,'soft rebooting')]


class ProofTest(unittest.TestCase):
    def test_short_power_confirmation_long_os_start(self):
        rows = events()
        [(request, anchor, evidence)] = app.reconcile(rows,BOOT,FACTS)
        self.assertEqual(evidence, (*BOOT,T+8954,T+145377,T+147536))
        self.assertEqual(evidence[-1]-app.millis(request['time']),147536)
        sql = app.statement(anchor, evidence)
        self.assertIn(rows[1][1], sql)
        self.assertIn('NOT EXISTS', sql)
        self.assertNotIn('UPDATE', sql)

    def test_power_on_does_not_inherit_shutdown(self):
        facts = [(T-200000, BOOT[0], app.DOWN, 1000000)]+FACTS[1:]
        proof = app.proof('power on', T+1000, T+app.WINDOW, BOOT, facts)
        self.assertEqual(proof, (*BOOT,None,T+145377,T+147536))
        self.assertIsNone(app.proof('power on', T+1000, T+app.WINDOW, BOOT, FACTS))

    def test_partial_or_mixed_boot_rejected(self):
        for facts in [FACTS[1:], FACTS[:-1], FACTS[:1]+FACTS[2:], FACTS+[FACTS[-1]],
                      [FACTS[0],(T+145377,BOOT[0],app.LISTEN,14998),FACTS[-1]],
                      [*FACTS[:-1],(T+147536,BOOT[1],app.MULTI,200000)]]:
            with self.subTest(facts=facts):
                self.assertEqual(list(app.reconcile(events(),BOOT,facts)),[])
        self.assertEqual(list(app.reconcile(events(),[BOOT[0],'3'*32,BOOT[1]],FACTS)),[])

    def test_mismatched_or_superseded_request(self):
        mismatched = events()
        mismatched[1] = event('accepted',64,3)
        for rows in [mismatched, events()+[event('accepted',50000,3)],
                     events()[:-1], events()[:-1]+[event('failed',8164,2,'soft rebooting')]]:
            with self.subTest(rows=rows):
                self.assertEqual(list(app.reconcile(rows,BOOT,FACTS)),[])

class OfflineExportTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.archive = Path(tmp.name)/'events.tsv'
        self.journal = Path(tmp.name)/'journal.txt'
        self.out = Path(tmp.name)/'review.sql'
        self.args = ['--node','91003','--events',str(self.archive),
                     '--journal',str(self.journal),'--output',str(self.out)]
        self.entries = [f'{t}\t{key.upper()}\t{json.dumps(data).encode().hex()}'
                        for t,key,data in events()]
        self.archive.write_text('\n'.join(self.entries), encoding='utf-8')
        self.lines = [app.NODES[91003][1], BOOT[1], '-1 '+BOOT[0], '0 '+BOOT[1], 'JOURNAL']
        for t,boot,msg,age in FACTS:
            row = {'_COMM':'sshd' if msg == app.LISTEN else 'systemd',
                   '_PID':'20' if msg == app.LISTEN else '1',
                   'MESSAGE':msg, '_BOOT_ID':boot,
                   '__REALTIME_TIMESTAMP':str(t*1000), '__MONOTONIC_TIMESTAMP':str(age*1000)}
            self.lines.append(json.dumps(row))
        self.journal.write_text('\n'.join(self.lines), encoding='utf-8')

    @patch('subprocess.run', side_effect=AssertionError('unexpected process'))
    @patch('site_power_history.database', side_effect=AssertionError('unexpected database access'))
    @patch('socket.socket', side_effect=AssertionError('unexpected network access'))
    def test_file_pair_produces_review_file_only(self,*_):
        with patch('builtins.print'):
            app.main(self.args)
            sql = self.out.read_text(encoding='ascii')
            self.assertEqual(sql.count('INSERT INTO'),1)
            self.assertIn(events()[1][1],sql)
            self.assertIn(str(T+147536),sql)
            with self.assertRaises(FileExistsError):
                app.main(self.args)
        self.assertEqual(self.out.read_text(encoding='ascii'),sql)

    def test_no_proof_no_output(self):
        self.journal.write_text('\n'.join(self.lines[:-1]), encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'no verified operations'):
            app.main(self.args)
        self.assertFalse(self.out.exists())

    def test_archive_integrity_required(self):
        stamp, digest, raw = self.entries[0].split('\t')
        for text in [str(T+1)+'\t'+digest+'\t'+raw, stamp+'\t'+'0'*64+'\t'+raw,
                     '\n'.join([self.entries[0]]*2), '', 'malformed']:
            self.archive.write_text(text, encoding='utf-8')
            with self.assertRaises(ValueError):
                app.main(self.args)
            self.assertFalse(self.out.exists())
        self.archive.write_text('\n'.join(self.entries), encoding='utf-8')
        with self.assertRaises(ValueError):
            app.archived(app.NODES[91004][0],self.archive)

    def test_remote_locations_rejected_before_io(self):
        for path in ['https://example.invalid/journal','//server/files/journal',r'\\server\files\journal']:
            with self.assertRaisesRegex(ValueError,'local files only'):
                app.local_path(path)

    def test_serial_and_boot_mismatch_rejected(self):
        for lines in [['bad','x'], [app.NODES[91003][1], BOOT[1], '0 '+BOOT[0], 'JOURNAL']]:
            self.journal.write_text('\n'.join(lines), encoding='utf-8')
            with self.assertRaises(ValueError):
                app.journal(91003,self.journal)

    def test_only_trusted_systemd_messages_and_truncation(self):
        row = dict(_COMM='systemd', _PID='1', _BOOT_ID=BOOT[1], MESSAGE=app.MULTI,
                   __REALTIME_TIMESTAMP=str(T*1000+999), __MONOTONIC_TIMESTAMP='1234999')
        lines = [app.NODES[91003][1], BOOT[1], '-1 '+BOOT[0], '0 '+BOOT[1], 'JOURNAL',
                 json.dumps(row), json.dumps({**row,'_PID':'42'}), json.dumps({**row,'_COMM':'other'})]
        self.journal.write_text('\n'.join(lines), encoding='utf-8')
        self.assertEqual(app.journal(91003,self.journal),(BOOT,[(T,BOOT[1],app.MULTI,1234)]))


if __name__ == '__main__':
    unittest.main()
