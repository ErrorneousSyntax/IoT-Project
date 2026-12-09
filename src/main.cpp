// Recording firmware: streams raw samples over USB serial at 1 kHz.
// Pipeline: sensors -> [main.cpp] -> USB serial -> analysis/core/record_baseline.py
// Use env:radio_on for baselines, so Wi-Fi is active as it is in health.cpp.
// Core 1 (loop) samples. Core 0 prints, and sends an MQTT test message every 5 s.
#include <Arduino.h>

#ifndef ENABLE_RADIO
#define ENABLE_RADIO 1
#endif

#if ENABLE_RADIO
#include <time.h>
#include <WiFi.h>
#include <PubSubClient.h>
#include "secrets.h"

const char* MQTT_HOST = "192.168.1.230";
const uint16_t MQTT_PORT = 1883;

WiFiClient mqttTransport;
PubSubClient mqttClient(mqttTransport);
#endif


#if READ_IMU
#include <Wire.h>

constexpr uint8_t MPU_ADDR = 0x68;
constexpr float ACCEL_COUNTS_PER_G = 16384.0f;
constexpr float GYRO_COUNTS_PER_DPS = 131.0f;

bool writeImuRegister(uint8_t reg, uint8_t value) {
    Wire.beginTransmission(MPU_ADDR);
    Wire.write(reg);
    Wire.write(value);
    return Wire.endTransmission() == 0;
}

bool setupImu() {
    Wire.begin(21, 22);
    Wire.setClock(400000);
    if (!writeImuRegister(0x6B, 0x00)) return false;
    delay(100);
    return writeImuRegister(0x1A, 0x00) &&  
           writeImuRegister(0x19, 0x00) &&  // 1 kHz output
           writeImuRegister(0x1C, 0x00) &&  // +/-2 g
           writeImuRegister(0x1B, 0x00);    // +/-250 degrees/s
}

int16_t readImuWord() {
    const int high = Wire.read();
    const int low = Wire.read();
    return static_cast<int16_t>((high << 8) | low);
}

bool readImu(int16_t (&values)[6]) {
    Wire.beginTransmission(MPU_ADDR);
    Wire.write(0x3B);
    if (Wire.endTransmission(false) != 0) return false;
    if (Wire.requestFrom(MPU_ADDR, 14, true) != 14) return false;
    for (int i = 0; i < 3; ++i) values[i] = readImuWord();
    readImuWord();  // Temperature
    for (int i = 3; i < 6; ++i) values[i] = readImuWord();
    return true;
}
#endif

constexpr int CURRENT_PIN = 34;
#if READ_RPM
constexpr int RPM_PIN = 27;
constexpr uint32_t RPM_INTERVAL_US = 500000;
static_assert(RPM_PULSES_PER_REV > 0, "RPM_PULSES_PER_REV must be positive");
portMUX_TYPE rpmMux = portMUX_INITIALIZER_UNLOCKED;
volatile uint32_t rpmPulses = 0;
uint32_t lastRpmUpdate;
float rpm = 0;

void IRAM_ATTR countRpmPulse() {
    portENTER_CRITICAL_ISR(&rpmMux);
    ++rpmPulses;
    portEXIT_CRITICAL_ISR(&rpmMux);
}
#endif
constexpr uint32_t SAMPLE_INTERVAL_US = 1000;  // 1000 Hz sampling frequency
uint32_t lastSample;
bool ready = true;

// One set of readings, passed from the sampling loop to the printing task.
struct Sample {
    uint32_t time;
#if READ_IMU
    int16_t imu[6];
#endif
#if READ_CURRENT
    int current;
#endif
#if READ_RPM
    float rpm;
#endif
};
QueueHandle_t sampleQueue;

// Runs on core 0, so that serial printing does not delay sampling on core 1.
void printTask(void *) {
    Sample sample;
    for (;;) {
        xQueueReceive(sampleQueue, &sample, portMAX_DELAY);  // Sleeps while empty.
        Serial.printf("%lu", static_cast<unsigned long>(sample.time));
#if READ_IMU
        Serial.printf(",%.4f,%.4f,%.4f,%.4f,%.4f,%.4f",
                      sample.imu[0] / ACCEL_COUNTS_PER_G,
                      sample.imu[1] / ACCEL_COUNTS_PER_G,
                      sample.imu[2] / ACCEL_COUNTS_PER_G,
                      sample.imu[3] / GYRO_COUNTS_PER_DPS,
                      sample.imu[4] / GYRO_COUNTS_PER_DPS,
                      sample.imu[5] / GYRO_COUNTS_PER_DPS);
#endif
#if READ_CURRENT
        Serial.printf(",%d", sample.current);
#endif
#if READ_RPM
        Serial.printf(",%.1f", sample.rpm);
#endif
        Serial.println();
    }
}

#if ENABLE_RADIO
void mqttTask(void *) {
    const String clientId = "modip-" + WiFi.macAddress();
    uint32_t lastAttempt = millis() - 5000;
    uint32_t lastPublish = millis();

    for (;;) {
        if (WiFi.status() == WL_CONNECTED) {
            if (!mqttClient.connected()) {
                if (millis() - lastAttempt >= 5000) {
                    Serial.println("MQTT: connecting...");

                    if (mqttClient.connect(clientId.c_str(), MQTT_USER, MQTT_PASS)) {
                        Serial.println("MQTT: connected");
                        lastPublish = millis() - 5000;
                    } else {
                        Serial.printf("MQTT: failed, state=%d\n",
                                      mqttClient.state());
                    }
                    lastAttempt = millis();
                }
            }

            if (mqttClient.connected()) {
                mqttClient.loop();

                if (millis() - lastPublish >= 5000) {
                    lastPublish = millis();
                    const bool sent = mqttClient.publish(
                        "modip/test", "hello from ESP32"
                    );
                    if (!sent) Serial.println("MQTT: publish failed");
                }
            }
        }

        vTaskDelay(pdMS_TO_TICKS(50));
    }
}
#endif



void setup() {
    Serial.setTxBufferSize(4096);  // Must come before begin().
    Serial.begin(SERIAL_BAUD);

#if ENABLE_RADIO
    WiFi.mode(WIFI_STA); //station mode - joining the network not as its own network
    WiFi.setAutoReconnect(true);
    WiFi.begin(WIFI_SSID, WIFI_PASS);
    unsigned long wifiStart = millis();
    mqttClient.setServer(MQTT_HOST, MQTT_PORT);

    while (WiFi.status() != WL_CONNECTED &&
        millis() - wifiStart < 15000) {
        delay(500);
        Serial.print(".");
    }

    if (WiFi.status() == WL_CONNECTED) {
        Serial.print("\nWi-Fi connected. IP: ");
        Serial.println(WiFi.localIP());
        configTime(0, 0, "pool.ntp.org", "time.nist.gov");
        struct tm timeinfo;
        if (getLocalTime(&timeinfo, 15000)) {
            Serial.print("UTC time: ");
            Serial.println(&timeinfo, "%Y-%m-%d %H:%M:%S");
        } else {
            Serial.println("Time sync failed.");
        }
    } else {
        Serial.println("\nWi-Fi connection timed out.");
    }
#endif

#if READ_CURRENT
    analogReadResolution(12);
    analogSetPinAttenuation(CURRENT_PIN, ADC_11db);
#endif

#if READ_IMU
    ready = setupImu();
    if (!ready) {
        Serial.println("ERROR: MPU6050 setup failed; check wiring and I2C address");
        return;
    }
#endif

    Serial.print("time_us");
#if READ_IMU
    Serial.print(",ax,ay,az,gx,gy,gz");
#endif
#if READ_CURRENT
    Serial.print(",adc_raw");
#endif
#if READ_RPM
    Serial.print(",rpm");
#endif
    Serial.println();
    sampleQueue = xQueueCreate(256, sizeof(Sample));
    xTaskCreatePinnedToCore(printTask, "print", 4096, nullptr, 1, nullptr, 0);
    lastSample = micros();
#if READ_RPM
    pinMode(RPM_PIN, INPUT);
    lastRpmUpdate = lastSample;
    attachInterrupt(digitalPinToInterrupt(RPM_PIN), countRpmPulse, RISING);
#endif

#if ENABLE_RADIO
    if (xTaskCreatePinnedToCore(
            mqttTask, "mqtt", 4096, nullptr, 1, nullptr, 0
        ) != pdPASS) {
        Serial.println("ERROR: MQTT task creation failed");
    }
#endif
}

void loop() {
    if (!ready) {
        delay(100);
        return;
    }

    const uint32_t now = micros();
    if (now - lastSample < SAMPLE_INTERVAL_US) return;
    lastSample = now;  // Skip missed intervals instead of emitting a burst.

#if READ_RPM
    if (now - lastRpmUpdate >= RPM_INTERVAL_US) {
        portENTER_CRITICAL(&rpmMux);
        const uint32_t end = micros();
        const uint32_t pulses = rpmPulses;
        rpmPulses = 0;
        portEXIT_CRITICAL(&rpmMux);
        rpm = (60000000.0f * pulses) / ((end - lastRpmUpdate) * float(RPM_PULSES_PER_REV));
        lastRpmUpdate = end;
    }
#endif

    Sample sample;
    sample.time = now;
#if READ_IMU
    if (!readImu(sample.imu)) return;
#endif
#if READ_CURRENT
    sample.current = analogRead(CURRENT_PIN);
#endif
#if READ_RPM
    sample.rpm = rpm;
#endif
    // Never wait here. If the queue is full, this sample is dropped and
    // appears as a gap in the timestamps.
    xQueueSend(sampleQueue, &sample, 0);
}
