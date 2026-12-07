#include <Arduino.h>
#include <PubSubClient.h>
#include <WiFi.h>
#include <Wire.h>
#include <time.h>

#include <memory>
#include <new>

#include "health_math.h"
#include "secrets.h"

namespace {

constexpr uint8_t MpuAddress = 0x68;
constexpr int CurrentPin = 34;
constexpr uint32_t SamplePeriodUs = 1000;
constexpr uint32_t ProbePeriodMs = 60000;
constexpr std::size_t ProbeWindows = 5;
constexpr std::size_t CaptureCapacity =
    ProbeWindows * health::WindowSize + health::SettlingUs / SamplePeriodUs;
constexpr char MqttHost[] = "192.168.1.230";
constexpr uint16_t MqttPort = 1883;
constexpr char HealthTopic[] = "motors/M02/health";

struct Sample {
    uint32_t time_us;
    int16_t az_counts;
    uint16_t adc_raw;

    double az() const { return az_counts / 16384.0; }
    double current() const { return adc_raw; }
};

WiFiClient transport;
PubSubClient mqtt(transport);
uint32_t next_probe;
uint32_t sequence = 0;
bool imu_ready;

bool write_imu_register(uint8_t reg, uint8_t value) {
    Wire.beginTransmission(MpuAddress);
    Wire.write(reg);
    Wire.write(value);
    return Wire.endTransmission() == 0;
}

bool setup_imu() {
    // Match main.cpp: same I2C bus, 1 kHz output, ±2 g and ±250 degrees/s.
    Wire.begin(21, 22);
    Wire.setClock(400000);
    if (!write_imu_register(0x6B, 0x00)) return false;
    delay(100);
    return write_imu_register(0x1A, 0x00) &&
           write_imu_register(0x19, 0x00) &&
           write_imu_register(0x1C, 0x00) &&
           write_imu_register(0x1B, 0x00);
}

bool read_az(int16_t& az) {
    // Request the same burst as main.cpp, retaining only its az word.
    Wire.beginTransmission(MpuAddress);
    Wire.write(0x3B);
    if (Wire.endTransmission(false) != 0) return false;
    const auto count = Wire.requestFrom(MpuAddress, std::size_t{14}, true);
    if (count != 14) return false;
    for (unsigned i = 0; i < 4; ++i) Wire.read();
    const uint16_t high = Wire.read();
    az = static_cast<int16_t>((high << 8) | Wire.read());
    while (Wire.available()) Wire.read();
    return true;
}

void radio_off() {
    if (mqtt.connected()) mqtt.disconnect();
    transport.stop();
    WiFi.mode(WIFI_OFF);
}

void service_system() { delay(1); }

health::Result capture_and_score() {
    if (!imu_ready) imu_ready = setup_imu();
    if (!imu_ready) return {};
    std::unique_ptr<Sample[]> samples(new (std::nothrow) Sample[CaptureCapacity]);
    if (!samples) {
        Serial.println("Health: sample allocation failed");
        return {};
    }

    // Record the settling interval too so its spacing contributes to the
    // recording median. Store elapsed micros() to handle timer wraparound.
    const uint32_t started = micros();
    uint32_t last = started - SamplePeriodUs;
    uint32_t first = 0;
    std::size_t captured = 0;
    std::size_t settled = 0;
    while (captured < CaptureCapacity && settled < ProbeWindows * health::WindowSize) {
        const uint32_t now = micros();
        const uint32_t elapsed = now - started;
        if (elapsed >= 15000000) break;
        if (now - last < SamplePeriodUs) continue;
        last = now;
        int16_t az;
        if (!read_az(az)) continue;
        if (!captured) first = elapsed;
        if (elapsed - first >= health::SettlingUs) ++settled;
        samples[captured++] = {elapsed, az, static_cast<uint16_t>(analogRead(CurrentPin))};
    }
    // The buffer and DFT workspace are released before Wi-Fi starts up again.
    return health::score(samples.get(), captured, ProbeWindows, service_system);
}

void publish_health(health::Verdict verdict) {
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.begin(WIFI_SSID, WIFI_PASS);
    const uint32_t wifi_start = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - wifi_start < 15000) delay(250);
    if (WiFi.status() != WL_CONNECTED) {
        Serial.println("Health: Wi-Fi connection timed out");
        return;
    }

    struct tm utc;
    if (!getLocalTime(&utc, 0)) {
        configTime(0, 0, "pool.ntp.org", "time.nist.gov");
    }
    // Use a JSON null if NTP has not supplied a valid clock.
    char timestamp[32] = "null";
    if (getLocalTime(&utc, 5000)) {
        strftime(timestamp, sizeof(timestamp), "\"%Y-%m-%dT%H:%M:%SZ\"", &utc);
    }

    const String client_id = "modip-health-" + WiFi.macAddress();
    char message[112];
    snprintf(message, sizeof(message), "{\"seq\":%lu,\"time\":%s,\"verdict\":\"%s\"}",
             static_cast<unsigned long>(sequence), timestamp, health::verdict_name(verdict));
    for (unsigned attempt = 0; attempt < 3; ++attempt) {
        if (mqtt.connect(client_id.c_str(), MQTT_USER, MQTT_PASS) &&
            mqtt.publish(HealthTopic, message)) {
            mqtt.loop();
            return;
        }
        mqtt.disconnect();
        Serial.printf("Health: MQTT attempt failed, state=%d\n", mqtt.state());
        delay(500);
    }
}

}  // namespace

void setup() {
    Serial.begin(921600);
    radio_off();
    analogReadResolution(12);
    analogSetPinAttenuation(CurrentPin, ADC_11db);
    imu_ready = setup_imu();
    transport.setTimeout(2);
    mqtt.setSocketTimeout(2);
    mqtt.setServer(MqttHost, MqttPort);
    next_probe = millis();
}

void loop() {
    if (static_cast<int32_t>(millis() - next_probe) < 0) {
        delay(25);
        return;
    }
    next_probe += ProbePeriodMs;
    ++sequence;
    radio_off();
    const auto result = capture_and_score();
    Serial.printf("Health %lu %s | Euclidean %.4f / %.4f | Mahalanobis %.4f / %.4f | RPM %.2f\n",
                  static_cast<unsigned long>(sequence), health::verdict_name(result.verdict),
                  result.euclidean, model::EuclideanThreshold,
                  result.mahalanobis, model::MahalanobisThreshold, result.rpm);
    Serial.printf("Windows: kept %u, gaps %u, knocks %u, unclear %u, off-speed %u\n",
                  static_cast<unsigned>(result.windows.size()), static_cast<unsigned>(result.gaps),
                  static_cast<unsigned>(result.knocks), static_cast<unsigned>(result.unclear),
                  static_cast<unsigned>(result.off_speed));
    publish_health(result.verdict);
    radio_off();
    // Skip missed ticks instead of running catch-up probes back-to-back.
    while (static_cast<int32_t>(millis() - next_probe) >= 0) next_probe += ProbePeriodMs;
}
