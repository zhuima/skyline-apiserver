import json
from pathlib import Path
import tempfile
import unittest
from collector import event, archive_records, boot_records, parse_journal, HISTORICAL
from test_collector import NODE, OTHER, MARKER, record

class SnapshotTests(unittest.TestCase):
    def test_scoped_safe_events(self):
        rows=[dict(event(at,'Ironic','',NODE),step=step,outcome='start') for at,step in
              [(170,'tear_down_agent'),(150,'prepare_instance_boot'),(100,'write_image')]]
        ok=dict(event(125,'IPA 归档','镜像已写入目标磁盘 /dev/sda。',NODE),step='write_image',archived=171)
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'events.json'
            path.write_text(json.dumps([ok,dict(ok,node=OTHER),dict(ok,message=MARKER),dict(ok,archived=800),
                 dict(ok,step='prepare_instance_boot'),dict(ok,time=event(185,'','','')['time'])]))
            found=list(archive_records(rows,path))
            self.assertEqual(len(found),1)
            self.assertEqual(found[0]['message'],ok['message'])
            self.assertNotIn(MARKER,json.dumps(found))
            rows.insert(1,event(155,'Ironic','',NODE,detail='active → deploying'))
            self.assertFalse(list(archive_records(rows,path)))
            path.write_text('broken')
            self.assertFalse(list(archive_records(rows,path)))
    def test_binding_of_ssh_check(self):
        with tempfile.TemporaryDirectory() as root:
            done=event(200,'Ironic','',NODE,detail='deploying → active')
            at=done['time']
            path=Path(root)/(NODE+'.json')
            report=dict(uuid=NODE,deployed=200,times={'init-local':220,'init':230,'modules:config':240,
                'modules:final':250,'finished':255},verified=300)
            path.write_text(json.dumps(report))
            self.assertEqual(list(boot_records([done],managed=Path(root))),[])
            report.update(source='controller',serial_match=True,deployment_time=at)
            path.write_text(json.dumps(report))
            found=list(boot_records([done],managed=Path(root)))
            self.assertEqual([x['source'] for x in found],['cloud-init']*5+['SSH'])
            self.assertTrue(all(x['detail'].startswith('管控端自动核验') for x in found))
            self.assertFalse(list(boot_records([dict(done,time=at.replace('.000','.005'))],managed=Path(root))))
            next_run=event(500,'Ironic','',NODE,detail='active → deploying')
            self.assertFalse(list(boot_records([next_run,done],managed=Path(root))))
            report.update(serial_match=False)
            path.write_text(json.dumps(report))
            self.assertFalse(list(boot_records([done],managed=Path(root))))

    def test_only_one_historical_manual_record(self):
        uid,at=HISTORICAL
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/(uid+'.json')
            report=dict(uuid=uid,deployed=1591764953,times={'init-local':1591765276,'init':1591765284,
                'modules:config':1591765294,'modules:final':1591765301,'finished':1591765301},verified=1591765484)
            path.write_text(json.dumps(report))
            done=dict(event(1591764953,'Ironic','',uid,detail='deploying → active'),time=at)
            found=list(boot_records([done],Path(root),Path(root)))
            self.assertEqual(len(found),6)
            self.assertTrue(all(x['detail'].startswith('历史人工核验') for x in found))
            self.assertFalse(list(boot_records([dict(done,time=at.replace('.573','.574'))],Path(root),Path(root))))
    def test_arguments_not_echoed(self):
        value="Executing {'step': 'write_image', 'args': {'password':'"+MARKER+"'}} on node "+NODE
        row=parse_journal(record('ironic.conductor.deployments',value))
        self.assertEqual((row['node'],row['step'],row['outcome']),(NODE,'write_image','start'))
        self.assertNotIn(MARKER,json.dumps(row))
