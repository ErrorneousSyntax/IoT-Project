"""Compile the actual replacement function with lightweight host hardware stubs."""
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
import unittest


@unittest.skipUnless(shutil.which('c++'),'Host C++ compiler required')
class FirmwareTest(unittest.TestCase):
    def test_json_nulls_boot_sequence_timestamp_and_buffers(self):
        function=(Path(__file__).resolve().parents[1]/'firmware_message.cpp').read_text()
        stubs=r'''
#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstdint>
#include <sys/time.h>
#include <string>
#include <vector>
using String=std::string;
const char* WIFI_SSID="test"; const char* WIFI_PASS="test";
const char* MQTT_USER="device"; const char* MQTT_PASS="test";
const char* HealthTopic="motors/M02/health";
constexpr int WIFI_STA=1,WL_CONNECTED=1;
uint32_t sequence=42;
uint32_t millis(){static uint32_t clock=0;return ++clock;}
void delay(unsigned){}
uint32_t esp_random(){return 0x1234abcd;}
struct Wifi { void mode(int){} void setAutoReconnect(bool){} void begin(const char*,const char*){} int status(){return WL_CONNECTED;} String macAddress(){return "00";} } WiFi;
struct SerialType { void println(const char*){} template<typename...T>void printf(const char*,T...){} } Serial;
void (*sync_cb)(struct timeval*)=nullptr;
bool perform_sync=true;
void sntp_set_time_sync_notification_cb(void(*cb)(struct timeval*)){sync_cb=cb;}
void configTime(int,int,const char*,const char*){if(perform_sync){struct timeval t;sync_cb(&t);}}
struct Mqtt { unsigned size=128;unsigned getBufferSize(){return size;}bool setBufferSize(unsigned s){size=s;return true;}bool connect(const char*,const char*,const char*){return true;}bool publish(const char*,const char*m){std::puts(m);return true;}void loop(){}void disconnect(){}int state(){return 0;} } mqtt;
namespace model { constexpr double MahalanobisThreshold=5.411670279; }
namespace health { enum class Verdict { Healthy, Unhealthy, NoData }; const char* verdict_name(Verdict v){return v==Verdict::Healthy?"HEALTHY":v==Verdict::Unhealthy?"UNHEALTHY":"NO_DATA";} struct Result{Verdict verdict;double mahalanobis;double rpm;std::vector<int>windows;}; }
'''
        tail=r'''
int main(int argc,char**){perform_sync=argc==1;
 publish_health({health::Verdict::Unhealthy,829.0603,4494.45,{1,2,3,4,5}});
 ++sequence;
 publish_health({health::Verdict::NoData,NAN,NAN,{}});
 return mqtt.size>=640?0:1;}
'''
        with tempfile.TemporaryDirectory() as directory:
            source=Path(directory)/'test.cpp';binary=Path(directory)/'test'
            source.write_text(stubs+function+tail)
            built=subprocess.run(['c++','-std=c++11',str(source),'-o',str(binary)],capture_output=True,text=True)
            self.assertEqual(built.returncode,0,built.stderr)
            synced=[json.loads(line) for line in subprocess.check_output([str(binary)],text=True).splitlines()]
            unsynced=[json.loads(line) for line in subprocess.check_output([str(binary),'no-sync'],text=True).splitlines()]
        self.assertEqual(set(synced[0]),{'boot','seq','sent_ms','verdict','distance','threshold','rpm','valid_windows'})
        self.assertEqual(synced[0]['boot'],synced[1]['boot'])
        self.assertEqual(synced[1]['seq'],43)
        self.assertGreater(synced[0]['sent_ms'],1_700_000_000_000)
        self.assertIsNone(unsynced[0]['sent_ms'])
        self.assertIsNone(synced[1]['distance'])
        self.assertIsNone(synced[1]['rpm'])
        self.assertEqual(synced[0]['valid_windows'],5)
