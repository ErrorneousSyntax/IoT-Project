import csv
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from db import Database, percentile
from main import create_app, load_config


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = {'motors': {'M02': {'baseline_rpm': 4500, 'ground_truth': 'unknown'}}}
        self.db = Database(Path(self.tmp.name)/'test.sqlite3', self.config)
        self.client = TestClient(create_app(self.db, mqtt_enabled=False))
        self.addCleanup(self.client.close)

    def put(self, seq=1, boot='boot-a', verdict='HEALTHY', received_ms=1_800_000_000_250, **extra):
        row = dict(boot=boot, seq=seq, sent_ms=received_ms-250, verdict=verdict,
                   distance=3, threshold=5.4, rpm=4455, valid_windows=5)
        row.update(extra)
        self.db.ingest('motors/M02/health', json.dumps(row).encode(), received_ms=received_ms)

    def test_protocol_persisted_and_not_rescored(self):
        self.put(verdict='UNHEALTHY',distance=0.1)
        latest = self.client.get('/motors/M02/latest').json()
        # Deliberate disagreement proves the Mac does not change the verdict.
        self.assertEqual(latest['verdict'], 'UNHEALTHY')
        self.assertEqual(latest['distance'], .1)
        self.assertEqual(latest['latency_ms'], 250)
        self.assertAlmostEqual(latest['rpm_change_percent'],-1)

    def test_sequence_gaps_per_boot_duplicates_late_and_reboot(self):
        for seq in [5,7,7]: self.put(seq)
        self.assertEqual(self.db.stats('M02')['lost_messages'],1)
        self.put(6)
        self.assertEqual(self.db.stats('M02')['lost_messages'],0)
        self.put(1,boot='boot-b')
        self.put(3,boot='boot-b')
        self.assertEqual(self.db.stats('M02')['lost_messages_per_boot'],{'boot-a':0,'boot-b':1})
        self.put(9,boot='boot-a')  # Delayed prior boot must not become latest.
        self.assertEqual(self.db.latest('M02')['boot'],'boot-b')
        self.assertEqual(self.db.stats('M02')['received_messages'],7)

    def test_three_unhealthy_gap_and_boot_rules(self):
        for seq in [1,2]:self.put(seq,verdict='UNHEALTHY')
        self.assertNotIn('THREE_UNHEALTHY',self.db.latest('M02')['alerts'])
        self.put(3,verdict='UNHEALTHY')
        self.assertIn('THREE_UNHEALTHY',self.db.latest('M02')['alerts'])
        self.put(3,verdict='UNHEALTHY')
        self.assertEqual(self.db.latest('M02')['unhealthy_streak'],3)
        self.put(5,verdict='UNHEALTHY')
        self.assertEqual(self.db.latest('M02')['unhealthy_streak'],1)
        self.put(1,boot='new',verdict='UNHEALTHY')
        self.assertEqual(self.db.latest('M02')['unhealthy_streak'],1)

    def test_silence_no_speed_and_invalid_messages(self):
        self.assertNotIn('SILENT',self.db.latest('M02',self.db.started_ms)['alerts'])
        self.assertIn('SILENT',self.db.latest('M02',self.db.started_ms+180001)['alerts'])
        start=1_800_000_000_000
        self.put(received_ms=start,verdict='NO_SPEED',distance=None,rpm=None,valid_windows=0)
        self.assertIn('NO_SPEED',self.db.latest('M02',start)['alerts'])
        self.assertNotIn('SILENT',self.db.latest('M02',start+180000)['alerts'])
        self.assertIn('SILENT',self.db.latest('M02',start+180001)['alerts'])
        for raw in [b'invalid',b'[]',b'{}',b'\xff']:
            self.db.ingest('motors/M02/health',raw)
        self.assertEqual(self.db.stats('M02')['invalid_messages'],4)
        self.assertEqual(self.db.latest('M02')['verdict'],'NO_SPEED')

    def test_latency_missing_and_future_clock(self):
        self.put(1)
        self.put(2,received_ms=1_800_000_001_000,sent_ms=1_800_000_000_500)
        self.put(3,sent_ms=None)
        self.put(4,sent_ms=1_900_000_000_000)
        stats=self.db.stats('M02')
        self.assertEqual(stats['latency_samples'],2)
        self.assertEqual(stats['latency_median_ms'],375)
        self.assertEqual(stats['latency_p95_ms'],487.5)
        self.assertEqual(stats['clock_error_samples'],1)
        self.assertEqual(percentile([], .95),None)

    def test_false_alarm_needs_independent_label(self):
        self.put(1,verdict='UNHEALTHY')
        self.assertIsNone(self.db.stats('M02')['false_alarm_count'])
        self.config['motors']['M02']['ground_truth']='healthy'
        self.put(2,verdict='UNHEALTHY')
        self.put(2,verdict='UNHEALTHY')
        self.put(3,verdict='HEALTHY')
        stats=self.db.stats('M02')
        self.assertEqual(stats['false_alarm_count'],1)
        self.assertEqual(stats['labelled_healthy_messages'],2)

    def test_history_since_pagination_and_csv(self):
        self.put(1,received_ms=1000,sent_ms=None)
        self.put(2,received_ms=2000,sent_ms=None)
        self.put(3,received_ms=2000,sent_ms=None)
        first=self.client.get('/motors/M02/history?since=2000&limit=1').json()
        second=self.client.get('/motors/M02/history?since=2000&after_id='+str(first[0]['id'])).json()
        self.assertEqual(first[0]['seq'],2)
        self.assertEqual(second[0]['seq'],3)
        self.assertEqual(self.client.get('/motors/M02/history?since=-1').status_code,422)
        self.assertEqual(self.client.get('/motors/M02/history?limit=9999999').status_code,422)
        self.assertEqual(self.client.get('/motors/NO/latest').status_code,404)
        rows=list(csv.DictReader(io.StringIO(self.client.get('/export.csv').text)))
        self.assertEqual(len(rows),3)
        self.assertNotIn('raw_payload',rows[0])
        self.assertEqual(sum(self.db.stats('M02')['bytes_per_day'].values()),self.db.stats('M02')['payload_bytes'])

    def test_restart_preserves_state_and_retained_does_not_refresh(self):
        self.put(1,verdict='UNHEALTHY')
        self.db=Database(self.db.path,self.config)
        self.put(2,verdict='UNHEALTHY')
        self.put(3,verdict='UNHEALTHY')
        payload=dict(boot='snapshot',seq=50,sent_ms=1000,verdict='HEALTHY',distance=1,threshold=5,rpm=4500,valid_windows=5)
        self.db.ingest('motors/M02/health',json.dumps(payload).encode(),retained=True)
        self.assertEqual(self.db.latest('M02')['verdict'],'UNHEALTHY')
        self.assertEqual(self.db.latest('M02')['unhealthy_streak'],3)

    def test_configuration_and_assets(self):
        root=Path(__file__).resolve().parents[1]
        self.assertEqual(load_config(root/'config.json')['motors']['M02']['baseline_rpm'],4593)
        for path in ['/', '/static/dashboard.js','/static/style.css','/status','/motors','/motors/M02/stats','/motors/M02/recent']:
            response=self.client.get(path)
            self.assertEqual(response.status_code,200)
            self.assertIn("frame-ancestors 'none'",response.headers['content-security-policy'])


if __name__=='__main__':unittest.main()
