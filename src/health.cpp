// Live firmware (env:health).
// Pipeline: MPU6050 + current sensor -> [health.cpp] -> MQTT motors/M04/health -> server_simple/
// Every 60 s, or on an MQTT "check" command or serial 'c': record 12 s at 1 kHz, score it
// with health_math.h, publish the result, then clear the samples.
// Core 1 (loop) samples and scores. Core 0 (mqtt_task) handles all MQTT traffic.
#include <Arduino.h>
#include <PubSubClient.h>
#include <WiFi.h>
#include <Wire.h>
#include <esp_sntp.h>
#include <esp_system.h>
#include <sys/time.h>
#include <time.h>

#include <atomic>
#include <cmath>
#include <cstdarg>
#include <cstring>
#include <memory>
#include <new>

#include "health_math.h"
#include "secrets.h"

namespace {

constexpr uint8_t MpuAddress = 0x68;
constexpr int CurrentPin = 34;
constexpr uint32_t SamplePeriodUs = 1000;
constexpr uint32_t CaptureDurationUs = 12000000;
constexpr uint32_t CheckPeriodMs = 60000;
constexpr std::size_t ProbeWindows = 5;
constexpr std::size_t CaptureCapacity =
    ProbeWindows * health::WindowSize + health::SettlingUs / SamplePeriodUs;
const IPAddress MqttHost(192, 168, 1, 230);
constexpr uint16_t MqttPort = 1883;
constexpr char HealthTopic[] = "motors/M04/health";
constexpr char CommandTopic[] = "motors/M04/command";
constexpr uint32_t MqttRetryMs = 5000;
constexpr UBaseType_t ReportCapacity = 10;
constexpr std::size_t MessageCapacity = 2048;

struct Sample {
    uint32_t time_us;
    int16_t az_counts;
    uint16_t adc_raw;

    double az() const { return az_counts / 16384.0; }
    double current() const { return adc_raw; }
};

std::unique_ptr<Sample[]> samples;

struct FeatureReport {
    health::ModelFeatures windows[ProbeWindows];
};

// FreeRTOS copies the snapshot by value. The queue owns any feature payload.
struct HealthReport {
    uint32_t sequence;
    health::Verdict verdict;
    double mahalanobis;
    double rpm;
    unsigned valid_windows;
    uint32_t score_ms;
    FeatureReport* features;
};

StaticQueue_t report_queue_state;
alignas(HealthReport) uint8_t report_queue_storage[ReportCapacity * sizeof(HealthReport)];
QueueHandle_t report_queue;
enum class CheckState : uint32_t { Idle, Requested, Running };
std::atomic<CheckState> check_state{CheckState::Idle};
uint32_t sequence = 0;
uint32_t last_auto_check;
bool imu_ready;
char boot_id[17];
std::atomic<bool> ntp_synced{false};

// Ask for a check. Ignored if one is already waiting or running.
void request_check() {
    auto expected = CheckState::Idle;
    check_state.compare_exchange_strong(expected, CheckState::Requested);
}

// Ask for the automatic check once every CheckPeriodMs.
void request_scheduled_check() {
    const uint32_t now = millis();
    const uint32_t elapsed = now - last_auto_check;
    if (elapsed >= CheckPeriodMs) {
        last_auto_check = now - elapsed % CheckPeriodMs;
        request_check();
    }
}

// PubSubClient reads at most one packet per loop() and omits the fixed header
// from its callback. Observe the first byte so the callback can reject RETAIN.
class CommandTransport final : public WiFiClient {
public:
    using WiFiClient::read;

    void begin_packet_read() { header_ = -1; }

    int read() override {
        const int byte = WiFiClient::read();
        if (header_ < 0 && byte >= 0) header_ = byte;
        return byte;
    }

    bool is_live_publish() const { return header_ >= 0 && (header_ & 0xf1) == 0x30; }

private:
    int header_ = -1;
};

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

void service_system() { delay(1); }

// Record up to 12 s of az and current, then score up to five 2 s windows.
health::Result capture_and_score(FeatureReport& features, uint32_t& score_ms) {
    if (!samples) return {};
    if (!imu_ready) imu_ready = setup_imu();
    if (!imu_ready) return {};

    // Record the settling interval too so its spacing contributes to the
    // recording median. Store elapsed micros() to handle timer wraparound.
    const uint32_t started = micros();
    uint32_t last = started - SamplePeriodUs;
    std::size_t captured = 0;
    while (captured < CaptureCapacity) {
        const uint32_t now = micros();
        const uint32_t elapsed = now - started;
        if (elapsed >= CaptureDurationUs) break;
        if (now - last < SamplePeriodUs) continue;
        last = now;
        int16_t az;
        if (!read_az(az)) continue;
        samples[captured++] = {elapsed, az, static_cast<uint16_t>(analogRead(CurrentPin))};
    }
    const uint32_t score_start = millis();
    try {
        auto result = health::score(samples.get(), captured, ProbeWindows, service_system,
                                    features.windows, ProbeWindows);
        score_ms = millis() - score_start;
        return result;
    } catch (const std::bad_alloc&) {
        score_ms = millis() - score_start;
        Serial.println("Health: scoring std::bad_alloc, returning NO_DATA");
        return {};
    }
}

// JSON has no NaN, so write missing numbers as null.
void format_json_number(char (&buffer)[32], double value) {
    if (std::isfinite(value)) {
        snprintf(buffer, sizeof(buffer), "%.17g", value);
    } else {
        snprintf(buffer, sizeof(buffer), "null");
    }
}

__attribute__((format(printf, 4, 5)))
bool append_json(char* message, std::size_t capacity, std::size_t& used,
                 const char* format, ...) {
    va_list args;
    va_start(args, format);
    const int count = vsnprintf(message + used, capacity - used, format, args);
    va_end(args);
    if (count < 0 || static_cast<std::size_t>(count) >= capacity - used) return false;
    used += count;
    return true;
}

bool append_feature_value(char* message, std::size_t capacity, std::size_t& used,
                          double value, std::size_t index) {
    const char* separator = index ? "," : "";
    return std::isfinite(value)
        ? append_json(message, capacity, used, "%s%.6g", separator, value)
        : append_json(message, capacity, used, "%snull", separator);
}

// Add "windows" (one feature row per window) and "features" (their medians).
bool append_features(char* message, std::size_t capacity, std::size_t& used,
                     const HealthReport& report) {
    if (!append_json(message, capacity, used, ",\"windows\":[")) return false;
    for (unsigned row = 0; row < report.valid_windows; ++row) {
        if (!append_json(message, capacity, used, "%s[", row ? "," : "")) return false;
        for (std::size_t col = 0; col < model::FeatureCount; ++col) {
            if (!append_feature_value(message, capacity, used, report.features->windows[row][col], col)) {
                return false;
            }
        }
        if (!append_json(message, capacity, used, "]")) return false;
    }
    if (!append_json(message, capacity, used, "],\"features\":[")) return false;
    for (std::size_t col = 0; col < model::FeatureCount; ++col) {
        double finite[ProbeWindows];
        std::size_t count = 0;
        for (unsigned row = 0; row < report.valid_windows; ++row) {
            const double value = report.features->windows[row][col];
            if (std::isfinite(value)) finite[count++] = value;
        }
        double median = health::Missing;
        if (count) {
            std::sort(finite, finite + count);
            median = count % 2 ? finite[count / 2] : (finite[count / 2 - 1] + finite[count / 2]) / 2;
        }
        if (!append_feature_value(message, capacity, used, median, col)) return false;
    }
    return append_json(message, capacity, used, "]");
}

// Build the JSON report and publish it. Features are left out if they do not fit.
bool publish_health(PubSubClient& mqtt, const HealthReport& report) {
    char distance[32], threshold[32], rpm[32];
    format_json_number(distance, report.mahalanobis);
    format_json_number(threshold, model::MahalanobisThreshold);
    format_json_number(rpm, report.rpm);

    char basic_message[512];
    const bool want_features = (report.features || report.valid_windows == 0) &&
                               mqtt.getBufferSize() >= MessageCapacity;
    std::unique_ptr<char[]> full_message(
        want_features ? new (std::nothrow) char[MessageCapacity] : nullptr);
    char* message = full_message ? full_message.get() : basic_message;
    const std::size_t capacity = full_message ? MessageCapacity : sizeof(basic_message);
    std::size_t used = 0;
    if (!append_json(message, capacity, used,
             "{\"boot\":\"%s\",\"seq\":%lu,\"verdict\":\"%s\","
             "\"distance\":%s,\"threshold\":%s,\"rpm\":%s,\"valid_windows\":%u,\"score_ms\":%lu",
             boot_id, static_cast<unsigned long>(report.sequence),
             health::verdict_name(report.verdict), distance, threshold, rpm, report.valid_windows,
             static_cast<unsigned long>(report.score_ms))) return false;
    const std::size_t basic_size = used;
    char sent_ms[24] = "null";
    // Leave room for the MQTT header, topic, and final timestamp field.
    const std::size_t feature_capacity = MessageCapacity - MQTT_MAX_HEADER_SIZE - 2 -
                                         sizeof(HealthTopic) - sizeof(",\"sent_ms\":}") -
                                         sizeof(sent_ms);
    if (full_message && !append_features(message, feature_capacity, used, report)) used = basic_size;

    struct timeval now;
    if (ntp_synced.load() && gettimeofday(&now, nullptr) == 0) {
        const auto epoch_ms = static_cast<long long>(now.tv_sec) * 1000 + now.tv_usec / 1000;
        snprintf(sent_ms, sizeof(sent_ms), "%lld", epoch_ms);
    }
    if (!append_json(message, capacity, used, ",\"sent_ms\":%s}", sent_ms)) return false;
    return mqtt.publish(HealthTopic, message);
}

void mqtt_task(void*) {
    // Keep all MQTT and socket operations on this task.
    CommandTransport transport;
    PubSubClient mqtt(transport);
    if (!mqtt.setBufferSize(MessageCapacity)) mqtt.setBufferSize(512);
    mqtt.setSocketTimeout(2);
    mqtt.setKeepAlive(60);  // ping every 60 s instead of the 15 s default: 75% less keepalive traffic
    mqtt.setServer(MqttHost, MqttPort);
    mqtt.setCallback([&transport](char* topic, uint8_t* payload, unsigned length) {
        if (transport.is_live_publish() && std::strcmp(topic, CommandTopic) == 0 &&
            length == 5 && std::memcmp(payload, "check", 5) == 0) {
            request_check();
        }
    });

    String client_id;
    uint32_t last_attempt = millis() - MqttRetryMs;
    bool ntp_started = false;
    for (;;) {
        const bool wifi_ready = WiFi.status() == WL_CONNECTED &&
                                WiFi.localIP() != IPAddress(0, 0, 0, 0);
        if (!wifi_ready) {
            if (mqtt.connected()) mqtt.disconnect();
        } else {
            if (!ntp_started) {
                WiFi.setSleep(false);
                configTime(0, 0, "pool.ntp.org", "time.nist.gov");
                client_id = "modip-health-" + WiFi.macAddress();
                ntp_started = true;
            }

            const uint32_t now = millis();
            if (!mqtt.connected() && now - last_attempt >= MqttRetryMs) {
                last_attempt = now;
                if (!mqtt.connect(client_id.c_str(), MQTT_USER, MQTT_PASS)) {
                    Serial.printf("Health: MQTT connection failed, state=%d\n", mqtt.state());
                } else if (!mqtt.subscribe(CommandTopic)) {
                    Serial.println("Health: MQTT command subscription failed");
                    mqtt.disconnect();
                }
            }

            HealthReport report;
            transport.begin_packet_read();
            if (mqtt.connected() && mqtt.loop() && xQueuePeek(report_queue, &report, 0) == pdTRUE) {
                if (publish_health(mqtt, report)) {
                    // Only this task consumes the queue, so the peeked head is still first.
                    xQueueReceive(report_queue, &report, 0);
                    delete report.features;
                    Serial.println("Health: MQTT sent");
                } else {
                    Serial.printf("Health: MQTT publish failed, state=%d\n", mqtt.state());
                    mqtt.disconnect();
                    last_attempt = millis();
                }
            }
        }
        vTaskDelay(pdMS_TO_TICKS(50));
    }
}

}  // namespace

void setup() {
    samples.reset(new (std::nothrow) Sample[CaptureCapacity]);
    Serial.begin(921600);
    if (!samples) Serial.println("Health: sample allocation failed, returning NO_DATA");
    snprintf(boot_id, sizeof(boot_id), "%08lx%08lx",
             static_cast<unsigned long>(esp_random()), static_cast<unsigned long>(esp_random()));
    sntp_set_time_sync_notification_cb([](struct timeval*) { ntp_synced.store(true); });
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.begin(WIFI_SSID, WIFI_PASS);
    analogReadResolution(12);
    analogSetPinAttenuation(CurrentPin, ADC_11db);
    imu_ready = setup_imu();
    report_queue = xQueueCreateStatic(ReportCapacity, sizeof(HealthReport),
                                      report_queue_storage, &report_queue_state);
    if (xTaskCreatePinnedToCore(mqtt_task, "health-mqtt", 6144, nullptr, 1, nullptr, 0) != pdPASS) {
        Serial.println("Health: MQTT task creation failed");
    }
    last_auto_check = millis();
}

void loop() {
    request_scheduled_check();
    while (Serial.available()) {
        if (Serial.read() == 'c') request_check();
    }
    if (check_state.load() != CheckState::Requested) {
        delay(25);
        return;
    }
    check_state.store(CheckState::Running);
    Serial.println("Health: check started");
    ++sequence;
    HealthReport report{};
    FeatureReport captured_features{};
    uint32_t score_ms = 0;
    {
        const auto result = capture_and_score(captured_features, score_ms);
        Serial.printf("Health %lu %s | Euclidean %.4f / %.4f | Mahalanobis %.4f / %.4f | RPM %.2f\n",
                      static_cast<unsigned long>(sequence), health::verdict_name(result.verdict),
                      result.euclidean, model::EuclideanThreshold,
                      result.mahalanobis, model::MahalanobisThreshold, result.rpm);
        Serial.printf("Windows: kept %u, gaps %u, knocks %u, unclear %u, off-speed %u\n",
                      static_cast<unsigned>(result.windows.size()), static_cast<unsigned>(result.gaps),
                      static_cast<unsigned>(result.knocks), static_cast<unsigned>(result.unclear),
                      static_cast<unsigned>(result.off_speed));
        report = {sequence, result.verdict, result.mahalanobis, result.rpm,
                  static_cast<unsigned>(result.windows.size()), score_ms, nullptr};
    }
    if (report.valid_windows) {
        report.features = new (std::nothrow) FeatureReport(captured_features);
    }
    if (xQueueSend(report_queue, &report, 0) != pdTRUE) {
        delete report.features;
        Serial.printf("Health: reporting queue full, dropped result %lu\n",
                      static_cast<unsigned long>(sequence));
    }
    if (samples) std::fill_n(samples.get(), CaptureCapacity, Sample{});
    Serial.printf("Health: free_heap=%lu, min_free_heap=%lu, max_alloc_heap=%lu bytes\n",
                  static_cast<unsigned long>(ESP.getFreeHeap()),
                  static_cast<unsigned long>(ESP.getMinFreeHeap()),
                  static_cast<unsigned long>(ESP.getMaxAllocHeap()));
    // Discard serial commands that arrived during this check.
    while (Serial.available()) Serial.read();
    request_scheduled_check();  // Skip scheduled checks that fell during this capture or score.
    check_state.store(CheckState::Idle);
}
