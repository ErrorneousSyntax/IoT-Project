"""A real authenticated localhost broker; never touches the live broker."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import paho.mqtt.client as mqtt
from fastapi.testclient import TestClient
from db import Database
from main import create_app
from messaging import start_subscriber

BROKER=shutil.which('mosquitto') or '/opt/homebrew/opt/mosquitto/sbin/mosquitto'
PASSWD=shutil.which('mosquitto_passwd') or '/opt/homebrew/bin/mosquitto_passwd'


def wait_for(condition, seconds=5):
    until=time.monotonic()+seconds
    while time.monotonic()<until:
        if condition():return
        time.sleep(.02)
    raise AssertionError('Timed out waiting for broker/message')


@unittest.skipUnless(Path(BROKER).exists() and Path(PASSWD).exists(),'Mosquitto and mosquitto_passwd needed')
class BrokerTest(unittest.TestCase):
    def test_server_user_subscription_persistence_rest_and_gap(self):
        with tempfile.TemporaryDirectory() as folder:
            folder=Path(folder)
            with socket.socket() as sock:
                sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
            password_file=folder/'passwords'
            subprocess.run([PASSWD,'-b','-c',str(password_file),'server','synthetic-test-only'],check=True,capture_output=True)
            conf=folder/'broker.conf'
            conf.write_text(f'listener {port} 127.0.0.1\nallow_anonymous false\npassword_file {password_file}\npersistence false\n')
            broker=subprocess.Popen([BROKER,'-c',str(conf)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            client=None;publisher=None
            try:
                def listening():
                    try:
                        with socket.create_connection(('127.0.0.1',port),timeout=.1):return True
                    except OSError:return False
                wait_for(listening)
                db=Database(folder/'messages.sqlite3',{'motors':{}})
                state={}
                with patch.dict(os.environ,{'MQTT_SERVER_PASS':'synthetic-test-only'}):
                    client=start_subscriber(db,state,'localhost',port)
                wait_for(lambda:state.get('subscribed'))
                publisher=mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
                publisher.username_pw_set('server','synthetic-test-only')
                publisher.connect('localhost',port);publisher.loop_start()
                for seq in [1,3]:
                    payload=dict(boot='test',seq=seq,sent_ms=None,verdict='UNHEALTHY',distance=8,
                                 threshold=5.4,rpm=4300,valid_windows=5)
                    publisher.publish('motors/TEST_MOTOR/health',json.dumps(payload),qos=1).wait_for_publish(3)
                wait_for(lambda:len(db.history('TEST_MOTOR'))==2)
                with TestClient(create_app(db,mqtt_enabled=False)) as api:
                    self.assertEqual(api.get('/motors/TEST_MOTOR/stats').json()['lost_messages'],1)
                    self.assertEqual(api.get('/motors/TEST_MOTOR/latest').json()['verdict'],'UNHEALTHY')
                    self.assertEqual(len(api.get('/motors/TEST_MOTOR/history?since=0').json()),2)
            finally:
                if publisher:publisher.disconnect();publisher.loop_stop()
                if client:client.disconnect();client.loop_stop()
                broker.terminate();broker.wait(timeout=3)
