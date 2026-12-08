import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
import contextlib
import io

ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('installer',ROOT/'install.py') if (ROOT/'install.py').exists() else None
if spec is not None and spec.loader is not None:
    installer=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
else:
    installer=None

ORIGINAL='''#include <Arduino.h>
void leave_me_alone() { sensor_read(); }
void publish_health(health::Verdict verdict) {
    if (mqtt.connected()) {
        mqtt.publish(HealthTopic, message);
    }
}
void loop() {
    sample_1000_hz();
    publish_health(result.verdict);
}
'''


@unittest.skipIf(installer is None,'Installer is only needed in the delivery bundle')
class InstallerTest(unittest.TestCase):
    def test_payload_and_call_only(self):
        patched=installer.patched_health(ORIGINAL)
        self.assertIn('void leave_me_alone() { sensor_read(); }',patched)
        self.assertIn('void loop() {\n    sample_1000_hz();\n    publish_health(result);\n}',patched)
        self.assertIn('"valid_windows',patched.replace('\\"','"'))
        self.assertEqual(patched.count('void publish_health('),1)
        with self.assertRaises(ValueError):installer.patched_health(patched)

    def test_install_does_not_touch_other_files_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            project=Path(folder);(project/'src').mkdir()
            (project/'src/health.cpp').write_text(ORIGINAL)
            (project/'src/main.cpp').write_text('unchanged')
            (project/'platformio.ini').write_text('unchanged config')
            with contextlib.redirect_stdout(io.StringIO()):
                installer.install(project)
            self.assertEqual((project/'src/main.cpp').read_text(),'unchanged')
            self.assertEqual((project/'platformio.ini').read_text(),'unchanged config')
            self.assertEqual((project/'server/health.cpp.before-mqtt').read_text(),ORIGINAL)
            self.assertTrue((project/'server/main.py').exists())
            with self.assertRaises(ValueError):installer.install(project)

    def test_unexpected_firmware_writes_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            project=Path(folder);(project/'src').mkdir()
            (project/'src/health.cpp').write_text('different code')
            (project/'platformio.ini').write_text('config')
            with self.assertRaises(ValueError):installer.install(project)
            self.assertFalse((project/'server').exists())


if __name__=='__main__':unittest.main()
