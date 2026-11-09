
// #include <Arduino.h>
// #include <Wire.h>

// #define MPU_ADDR 0x68
// #define SAMPLE_INTERVAL_US 1000


// uint32_t lastSample = 0;

// void setup() {
//     Serial.begin(921600);
//     Wire.begin(21, 22);
//     Wire.setClock(400000);

//     // Wake up MPU6050
//     Wire.beginTransmission(MPU_ADDR);
//     Wire.write(0x6B);
//     Wire.write(0x00);
//     Wire.endTransmission();

//     // DLPF_CFG = 0, accelerometer bandwidth ~260 Hz
//     Wire.beginTransmission(MPU_ADDR);
//     Wire.write(0x1A);
//     Wire.write(0x00);
//     Wire.endTransmission();

//     delay(100);
//     Serial.println("READY");
// }

// void loop() {
//   static uint32_t lastSample = 0;
//   //sampling micros
//   if ((uint32_t)(micros() - lastSample) < SAMPLE_INTERVAL_US)
//       return;

//   lastSample = micros();

//     //read data
//     Wire.beginTransmission(MPU_ADDR);
//     Wire.write(0x3B);
//     if (Wire.endTransmission(false) != 0) return;

//     if (Wire.requestFrom(MPU_ADDR, 14, true) != 14) return;

//     int16_t ax = (Wire.read() << 8) | Wire.read();
//     int16_t ay = (Wire.read() << 8) | Wire.read();
//     int16_t az = (Wire.read() << 8) | Wire.read();

//     Wire.read(); Wire.read(); // Skip temperature

//     int16_t gx = (Wire.read() << 8) | Wire.read();
//     int16_t gy = (Wire.read() << 8) | Wire.read();
//     int16_t gz = (Wire.read() << 8) | Wire.read();

//     //print data
//     Serial.printf("%lu,%.4f,%.4f,%.4f,%.4f,%.4f,%.4f\n",
//         (unsigned long)lastSample,
//         ax / 16384.0f,
//         ay / 16384.0f,
//         az / 16384.0f,
//         gx / 131.0f,
//         gy / 131.0f,
//         gz / 131.0f
//     );


// }


#include <Arduino.h>

const int CURRENT_PIN = 34;
const uint32_t SAMPLE_INTERVAL_US = 1000; // 1 ms

uint32_t nextSample = 0;

void setup() {
    Serial.begin(115200);

    analogReadResolution(12);
    analogSetPinAttenuation(CURRENT_PIN, ADC_11db);

    delay(1000);
    nextSample = micros();

    Serial.println("time_us,adc_raw");
}

void loop() {
    uint32_t now = micros();

    if ((int32_t)(now - nextSample) >= 0) {
        nextSample += SAMPLE_INTERVAL_US;

        int raw = analogRead(CURRENT_PIN);

        Serial.printf("%lu,%d\n", (unsigned long)now, raw);
    }
}

