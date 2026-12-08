"""Publish clearly named synthetic reports through the same MQTT/SQLite path."""
import argparse
import json
import os
import time
import uuid
import paho.mqtt.client as mqtt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--motor', default='DEMO_MOTOR')
    parser.add_argument('--interval', type=float, default=2)
    parser.add_argument('--count', type=int, default=12)
    parser.add_argument('--skip-seq', type=int, default=5)
    parser.add_argument('--username', default='server', help='Broker user with publish permission')
    args = parser.parse_args()
    import re
    if not re.fullmatch(r'[A-Za-z0-9_-]+', args.motor) or args.interval <= 0 or args.count < 1:
        parser.error('Invalid motor, count or interval')
    password = os.environ.get('MQTT_SERVER_PASS')
    if not password:
        parser.error('Set MQTT_SERVER_PASS in this terminal')
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id='modip-fake-'+uuid.uuid4().hex[:8])
    client.username_pw_set(args.username, password)
    client.connect('localhost', 1883)
    client.loop_start()
    boot = 'fake-'+uuid.uuid4().hex[:16]
    try:
        for seq in range(1, args.count+1):
            if seq == args.skip_seq:
                continue  # Intentional missing report for the stats test.
            verdict = 'HEALTHY' if seq < 7 else 'UNHEALTHY' if seq < 10 else 'NO_SPEED'
            data = dict(boot=boot, seq=seq, sent_ms=time.time_ns()//1_000_000,
                        verdict=verdict, distance=3.0 if verdict=='HEALTHY' else 8.0 if verdict=='UNHEALTHY' else None,
                        threshold=5.4, rpm=4500 if verdict=='HEALTHY' else 4200 if verdict=='UNHEALTHY' else None,
                        valid_windows=0 if verdict=='NO_SPEED' else 5)
            pending = client.publish(f'motors/{args.motor}/health', json.dumps(data), qos=1)
            pending.wait_for_publish(timeout=5)
            if not pending.is_published():
                raise RuntimeError('Message was not acknowledged; check broker ACL/login')
            print(f'SYNTHETIC {args.motor}: {seq} {verdict}', flush=True)
            time.sleep(args.interval)
    finally:
        client.disconnect()
        client.loop_stop()


if __name__ == '__main__':
    main()
