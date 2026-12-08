// Replacement for publish_health() only. The installer adds its required includes.
void publish_health(const health::Result& result) {
    static char boot[17] = "";
    static bool ntp_started = false;
    static std::atomic<bool> ntp_synced{false};

    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.begin(WIFI_SSID, WIFI_PASS);
    const uint32_t wifi_start = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - wifi_start < 15000) delay(250);
    if (WiFi.status() != WL_CONNECTED) {
        Serial.println("Health: Wi-Fi connection timed out");
        return;
    }
    if (!boot[0]) {
        snprintf(boot, sizeof(boot), "%08lx%08lx",
                 static_cast<unsigned long>(esp_random()),
                 static_cast<unsigned long>(esp_random()));
    }
    if (!ntp_started) {
        sntp_set_time_sync_notification_cb([](struct timeval*) {
            ntp_synced.store(true, std::memory_order_relaxed);
        });
        configTime(0, 0, "pool.ntp.org", "time.nist.gov");
        ntp_started = true;
    }
    const uint32_t sync_start = millis();
    while (!ntp_synced.load(std::memory_order_relaxed) && millis() - sync_start < 5000) delay(50);

    if (mqtt.getBufferSize() < 640 && !mqtt.setBufferSize(640)) {
        Serial.println("Health: MQTT buffer allocation failed");
        return;
    }
    char distance[32] = "null", threshold[32] = "null", rpm[32] = "null";
    if (std::isfinite(result.mahalanobis)) snprintf(distance, sizeof(distance), "%.8g", result.mahalanobis);
    if (std::isfinite(model::MahalanobisThreshold)) snprintf(threshold, sizeof(threshold), "%.8g", model::MahalanobisThreshold);
    if (std::isfinite(result.rpm)) snprintf(rpm, sizeof(rpm), "%.8g", result.rpm);
    const String client_id = "modip-health-" + WiFi.macAddress();

    for (unsigned attempt = 0; attempt < 3; ++attempt) {
        if (mqtt.connect(client_id.c_str(), MQTT_USER, MQTT_PASS)) {
            // Stamp each attempt after connect, immediately before formatting/publish.
            char sent_ms[24] = "null";
            struct timeval utc;
            if (ntp_synced.load(std::memory_order_relaxed) && gettimeofday(&utc, nullptr) == 0 && utc.tv_sec >= 1577836800) {
                const uint64_t epoch_ms = static_cast<uint64_t>(utc.tv_sec) * 1000ULL + utc.tv_usec / 1000;
                snprintf(sent_ms, sizeof(sent_ms), "%llu", static_cast<unsigned long long>(epoch_ms));
            }
            char message[512];
            const int length = snprintf(message, sizeof(message),
                "{\"boot\":\"%s\",\"seq\":%lu,\"sent_ms\":%s,\"verdict\":\"%s\","
                "\"distance\":%s,\"threshold\":%s,\"rpm\":%s,\"valid_windows\":%u}",
                boot, static_cast<unsigned long>(sequence), sent_ms,
                health::verdict_name(result.verdict), distance, threshold, rpm,
                static_cast<unsigned>(result.windows.size()));
            if (length < 0 || static_cast<size_t>(length) >= sizeof(message)) {
                Serial.println("Health: JSON buffer too small");
                return;
            }
            if (mqtt.publish(HealthTopic, message)) {
                mqtt.loop();
                Serial.println("Health: MQTT health report sent");
                return;
            }
        }
        Serial.printf("Health: MQTT attempt failed, state=%d\n", mqtt.state());
        mqtt.disconnect();
        delay(500);
    }
}
