"""Offline transitions, scope, matching & time rounding. No device requests."""
from unittest.mock import patch
import unittest
import boot_watch as watcher
import site_power_history as app
from test_power_archive import event, fact

NODE = list(watcher.TARGETS)[1]
ZERO = 1800000000000


def sample():
    return [event(phase, elapsed, req, act, NODE)
            for phase, elapsed, req, act in [
                ('request',0,1,'soft rebooting'), ('accepted',0.1,1,''),
                ('sent',2,2,'soft rebooting'), ('ack',3,2,''),
                ('success',8.2,2,'soft rebooting')]]


def tasks(rows, now=10):
    data = {'generated_at':event('ack',now)['time'],'events':rows}
    return watcher.tasks(data, ZERO+now*1000)


class Tests(unittest.TestCase):
    def test_only_dispatched_starts(self):
        rows = sample()
        self.assertFalse(tasks(rows[:2]))
        self.assertIn(NODE,tasks(rows[:3]))
        self.assertIn(NODE,tasks(rows[::-1]))
        self.assertFalse(tasks(rows,601))
        self.assertFalse(tasks(rows[:4]+[event('failed',8.2,2,'soft rebooting',NODE)]))
        self.assertFalse(tasks([dict(x,node='00000000-0000-0000-0000-000000000001') for x in rows]))

    def test_superseded(self):
        rows = sample()+[event('request',9,3,'soft power off',NODE)]
        self.assertIn(NODE,tasks(rows+[event('rejected',9.1,3,'',NODE)]))
        self.assertFalse(tasks(rows+[event('accepted',9.1,3,'',NODE)]))

    @patch.object(watcher,'query',return_value=[])
    def test_positive_without_outage_is_inconclusive(self, mock):
        state=watcher.Observation(NODE,'00'*32)
        for t in (0,5000,10000):
            state.update('reachable',ZERO+t)
        self.assertFalse(state.done)
        self.assertEqual(mock.call_count,1)
        state.update('unreachable', ZERO+15000)
        state.update('reachable', ZERO+20000)
        self.assertEqual(mock.call_count,1)

    @patch.object(watcher,'query',return_value=[])
    def test_disconnected_recovered_and_host_key(self, mock):
        state=watcher.Observation(NODE,'00'*32)
        state.update('unreachable',ZERO+1000)
        state.update('unreachable',ZERO+6000)
        self.assertEqual(state.down,ZERO+1000)
        state.update('reachable',ZERO+111000)
        self.assertFalse(state.done)
        state.update('reachable',ZERO+116000)
        self.assertTrue(state.done)
        self.assertEqual(mock.call_count,3)
        state=watcher.Observation(NODE,'01'*32)
        state.update('mismatch',ZERO+120000)
        self.assertTrue(state.done)
        self.assertEqual(mock.call_count,4)

    def test_readback(self):
        rows=sample()
        key=fact(rows[1])[1]
        cases=[
            ('0 0 0 0 0','pending',50),
            ('0 0 0 0 0','timeout',601),
            ('0 0 0 11000 135000','observed',150),
            ('0 0 0 11000 135000','pending',60),
            ('13000 145377 147536 0 0','verified',150),
            ('140000 100000 120000 0 0','pending',150),
        ]
        for raw, expected, sec in cases:
            values=[str(ZERO+int(x)) if x!='0' else x for x in raw.split()]
            with patch.object(app,'database',return_value=['\t'.join([key]+values)]):
                result=app.boot_times(NODE,rows,ZERO+sec*1000)
            self.assertEqual(len(result),1)
            item=result[0]
            self.assertEqual(item['status'],expected)
            self.assertEqual(item['request_id'],rows[1]['request_id'])
            self.assertEqual(item['accepted_at'],rows[1]['time'])
            if expected=='verified':
                self.assertEqual(app.millis(item['multi_user_at']),ZERO+147536)
            else:
                self.assertNotIn('multi_user_at',item)


if __name__ == '__main__':
    unittest.main()
