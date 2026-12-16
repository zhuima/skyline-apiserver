"""Synthetic records only. No DB, API calls or credentials."""
import datetime as dt
import json
import unittest
from unittest.mock import patch
import site_deployment_history as h

NODE='11111111-2222-3333-4444-555555555555'
OTHER='11111111-2222-3333-4444-666666666666'


def at(delta):
    return dt.datetime.fromtimestamp(1800000000+delta,dt.timezone.utc).isoformat(timespec='milliseconds')


def event(delta,detail='',source='Ironic',**kwargs):
    return dict(dict(node=NODE,source=source,time=at(delta),message='步骤记录',
                     level='info',detail=detail,request_id=''),**kwargs)


FIRST=event(0,'available → deploying')
WRITE=event(8,step='write_image',outcome='start')
FINISH=event(48,'deploying → active')
VERIFY=event(71,'历史人工核验 · 核验完成时刻','SSH',message='公钥登录成功，已核对设备序列号')
PAST=[FIRST,WRITE,FINISH,VERIFY]


class TestDeploymentHistory(unittest.TestCase):
    def test_strict_scope(self):
        self.assertEqual(h.parse_query('deployment='+NODE),NODE)
        for q in ['deployment=abc','deployment=','deployment='+NODE+'&other=1','deployment='+NODE+'/', 'node='+NODE]:
            with self.assertRaises(ValueError):
                h.parse_query(q)

    def test_archive_survives_expiration(self):
        snapshot={'generated_at':at(96000),'events':[event(95555,'',node=OTHER)]}
        with patch.object(h,'feed',return_value=snapshot),patch.object(h,'database',return_value=[
                h.serialize(row).hex() for row in PAST]) as db:
            doc=json.loads(h.read_deployment(NODE))
            self.assertTrue(doc['deployment_archived'])
            self.assertEqual(doc['events'],list(reversed(PAST)))
            self.assertIn(NODE.replace('-',''),db.call_args.args[0])
            self.assertFalse(doc['archive_unavailable'])

    def test_new_run_and_failure_never_borrow_previous_receipts(self):
        start=event(900,'active → deploying')
        failure=event(955,'wait call-back → deploy failed',level='error')
        for events in [[start],[failure,start]]:
            result,archived=h.merge(NODE,dict(events=events),PAST)
            self.assertEqual(result,events)
            self.assertFalse(archived)
        result,_=h.merge(NODE,dict(events=[event(956,'管控端自动核验 · 无效','SSH')]),PAST+[start,failure])
        self.assertEqual(result,[failure,start])

    def test_partial_live_window_and_duplicate_evidence(self):
        outside=event(100, message='电源操作成功 · 开机')
        for visible in [[outside,VERIFY],[FINISH,WRITE],list(reversed(PAST))]:
            result,archived=h.merge(NODE,dict(events=visible),PAST+[event(8,node=OTHER)])
            self.assertEqual(result,list(reversed(PAST)))
            self.assertEqual(archived,len(visible)<len(PAST))

    def test_idempotent_ingestion_filtering_and_power_separation(self):
        rows=[*PAST,FIRST,dict(FIRST,secret='marker'),event(700,power_phase='success'),
              event(15,detail='password=marker'), event(11,request_id='not-a-request-id'),
              event(15,detail='https://invalid'),event(34,source='Redfish')]
        with patch.object(h,'database') as db:
            seen=h.save(rows,set())
            self.assertEqual(len(seen),4)
            self.assertEqual(h.save(rows,seen),seen)
            db.assert_called_once()
            self.assertNotIn('marker'.encode().hex(),db.call_args.args[0])
            self.assertTrue(db.call_args.kwargs['writer'])

    def test_database_failure_keeps_live_and_rejects_wrong_node(self):
        snapshot=dict(generated_at=at(48),events=[FINISH,WRITE,FIRST])
        with patch.object(h,'feed',return_value=snapshot),patch.object(h,'database',side_effect=h.HistoryUnavailable):
            doc=json.loads(h.read_deployment(NODE))
            self.assertTrue(doc['archive_unavailable'])
            self.assertFalse(doc['deployment_archived'])
            self.assertEqual(doc['events'],[FINISH,WRITE,FIRST])
        with patch.object(h,'database',return_value=[h.serialize(dict(FIRST,node=OTHER)).hex()]):
            with self.assertRaises(h.HistoryUnavailable):
                list(h.archived(NODE))
        with patch.object(h,'feed',side_effect=FileNotFoundError),patch.object(h,'archived',return_value=PAST):
            self.assertTrue(json.loads(h.read_deployment(NODE))['deployment_archived'])
