"""Offline tests with synthetic collector events and no service credentials."""
import datetime as dt
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import site_power_history as app

NODE = '00000000-0000-0000-0000-000000000001'
OTHER = '00000000-0000-0000-0000-000000000002'
PREFIX = '/site-power-history/'


def event(phase, elapsed, req=1, action='', node=NODE):
    source = next(k for k, v in app.SOURCES.items() if phase in v)
    stamp = dt.datetime.fromtimestamp(1800000000+elapsed, dt.timezone.utc)
    return dict(time=stamp.isoformat(timespec='milliseconds'), source=source,
                node=node, request_id='req-00000000-0000-0000-0000-%012d' % req,
                power_phase=phase, power_action=action, level='info',
                message='记录 '+phase, detail='')


def fact(row):
    return app.millis(row['time']), app.encode(row)[0], row


class Archive(unittest.TestCase):
    def test_insert_skips_repeats_and_extra_fields(self):
        a = event('request', 0)
        b = event('accepted', 1)
        c = event('accepted', 1, node=OTHER)
        doc = {'events': [a, b, b, c, {**a, 'secret':'must not leave the collector'},
                          {'message':'ordinary event'}]}
        with patch.object(app, 'database') as db:
            seen = app.save(doc, set())
            self.assertEqual(len(seen), 3)
            self.assertEqual(seen, app.save(doc, seen))
            self.assertEqual(db.call_count, 1)
            sql = db.call_args[0][0]
            self.assertTrue(db.call_args[1]['writer'])
            self.assertNotIn(b'must not leave'.hex(), sql)
            self.assertTrue(sql.startswith('INSERT IGNORE'))

    def test_invalid_facts_never_enter_archive(self):
        for field, value in (('node','bogus'), ('request_id','arbitrary'), ('detail','cookie=123'),
                             ('message','password'), ('source','BMC'), ('level',3),
                             ('time','no clock'), ('power_action','unrecognized')):
            with self.subTest(field=field), patch.object(app, 'database') as db:
                with self.assertRaises(ValueError):
                    app.save({'events':[{**event('request', 0), field:value}]}, set())
                db.assert_not_called()

    def test_checkpoint_only_on_success_and_delay_is_visible(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'feed'
            checkpoint = Path(folder)/'watermark'
            old = dt.datetime.fromtimestamp(time.time()-60, dt.timezone.utc).isoformat()
            now = dt.datetime.now(dt.timezone.utc).isoformat()
            path.write_text(json.dumps({'generated_at':now, 'events':[event('ack', 2)]}))
            checkpoint.write_text(old)
            # Windows lacks these two Linux-only flags. The test only opens
            # its temporary regular file. The deployed service requires both.
            with (patch.object(app, 'WATERMARK', checkpoint), patch.object(app, 'database') as db,
                  patch.object(app.os, 'O_NONBLOCK', getattr(app.os, 'O_NONBLOCK', 0), create=True),
                  patch.object(app.os, 'O_NOFOLLOW', getattr(app.os, 'O_NOFOLLOW', 0), create=True)):
                db.side_effect = app.HistoryUnavailable()
                with self.assertRaises(app.HistoryUnavailable):
                    app.ingest(path, set())
                db.side_effect = None
                db.return_value = []
                body = json.loads(app.read_history(NODE, 1, None))
                self.assertEqual(body['generated_at'], old)
                self.assertFalse(body['healthy'])
                app.ingest(path, set())
                body = json.loads(app.read_history(NODE, 1, None))
                self.assertTrue(body['healthy'])
                self.assertEqual(body['generated_at'], now)

    def test_cursor_parsing_and_scope(self):
        mark = (1800000000000, 'ab'*32)
        code = app.cursor(NODE, mark)
        self.assertEqual(app.parse_args(PREFIX+NODE, 'before='+code+'&limit=1'), (NODE, 1, mark))
        self.assertEqual(app.parse_args(PREFIX+NODE, ''), (NODE, 20, None))
        with self.assertRaises(ValueError):
            app.parse_args(PREFIX+OTHER, 'before='+code)
        for query in ('limit=51', 'limit=0', 'limit=+1', 'limit=1&limit=1', 'limit=20&token=x',
                      'before=', 'before=bad', 'limit=1%20OR%201', 'unknown=1'):
            with self.assertRaises(ValueError):
                app.parse_args(PREFIX+NODE, query)
        for path in (PREFIX+NODE+'/extra', PREFIX+NODE+'/..', PREFIX+NODE+'%00', PREFIX+'name'):
            with self.assertRaises(ValueError):
                app.parse_args(path, '')

    def test_rejection_during_operation_is_its_own_page(self):
        first = [event('request',0,1,'soft rebooting'), event('accepted',1,1),
                 event('sent',2,3,'soft rebooting'), event('ack',4,3),
                 event('success',5,3,'soft rebooting')]
        denied = [event('request',2.5,2,'power off'), event('rejected',3,2)]
        rows = [fact(r) for r in reversed(first+denied)]
        f, d = fact(first[1]), fact(denied[1])
        self.assertEqual(app.group(rows, [d[1]]), denied)
        self.assertEqual(app.group(rows, [f[1]]), first)
        self.assertEqual(app.group(rows, [d[1], f[1]]), denied+first)
        anchors = [f'{t}\t{k.upper()}' for t,k,_ in (d,f)]
        facts = [key.upper()+'\t'+json.dumps(r).encode().hex() for _,key,r in rows]
        with patch.object(app, 'database', side_effect=[anchors, facts, anchors[1:], facts]):
            page1, code = app.page(NODE,1,None)
            self.assertEqual(page1, denied)
            page2, end = app.page(*app.parse_args(PREFIX+NODE,'limit=1&before='+code))
            self.assertEqual(page2, first)
            self.assertIsNone(end)

    def test_matching_closes_at_terminal_or_next_anchor(self):
        first = [event('request',1,1,'power on'), event('accepted',1,1)]
        second = [event('request',4,2,'power off'), event('accepted',4,2),
                  event('sent',5,9), event('failed',6,9,'power off')]
        other = [event('sent',0), event('success',2,9,'power off'),
                 event('success',7,9,'power off')]
        rows = [fact(r) for r in reversed(first+second+other)]
        self.assertEqual(app.group(rows, [fact(first[1])[1], fact(second[1])[1]]), first+second)

    def test_old_or_unanchored_conductor_work_is_excluded(self):
        accepted = event('accepted',0)
        rows = [fact(row) for row in [event('sent',-1), accepted, event('success',3601)]]
        self.assertEqual(app.group(rows, [fact(accepted)[1]]), [accepted])

    def test_read_refuses_corrupt_or_other_node_rows(self):
        row = event('accepted',0,node=OTHER)
        at, key, _ = fact(row)
        with patch.object(app, 'database', side_effect=[
                [f'{at}\t{key}'], [key+'\t'+json.dumps(row).encode().hex()]]):
            with self.assertRaises(app.HistoryUnavailable):
                app.read_history(NODE,20,None)


if __name__ == '__main__':
    unittest.main()
