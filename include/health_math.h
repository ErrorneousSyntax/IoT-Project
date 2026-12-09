// Health scoring on the ESP32: raw samples in, verdict out.
// Pipeline: health.cpp samples + model.h baseline -> [health_math.h] -> verdict
// Same maths as analysis/core/health_index.py. tests/test_health_math.py compares the two.
#pragma once

#include <algorithm>
#include <array>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <memory>
#include <type_traits>
#include <utility>
#include <vector>

#include "model.h"

namespace health {

constexpr std::size_t WindowSize = 2000;
constexpr std::size_t NyquistBin = WindowSize / 2;
constexpr std::size_t RawFeatureCount = 10;
constexpr double SettlingUs = 2000000.0;
constexpr double Pi = 3.14159265358979323846;
constexpr double Missing = std::numeric_limits<double>::quiet_NaN();

enum class Verdict { Healthy, Unhealthy, NoSpeed, NoData };

inline const char* verdict_name(Verdict verdict) {
    switch (verdict) {
        case Verdict::Healthy: return "HEALTHY";
        case Verdict::Unhealthy: return "UNHEALTHY";
        case Verdict::NoSpeed: return "NO_SPEED";
        case Verdict::NoData: return "NO_DATA";
    }
    return "NO_DATA";
}

struct WindowScore {
    std::size_t index;
    double euclidean;
    double mahalanobis;
    double rpm;
};

using ModelFeatures = std::array<double, model::FeatureCount>;

struct Result {
    Verdict verdict = Verdict::NoData;
    std::vector<WindowScore> windows;
    std::size_t gaps = 0;
    std::size_t knocks = 0;
    std::size_t unclear = 0;
    std::size_t off_speed = 0;
    double euclidean = Missing;
    double mahalanobis = Missing;
    double rpm = Missing;
};

// Work in place. Average the two middle values for an even count, as NumPy does.
template <typename T>
double median(std::vector<T>& values) {
    if (values.empty()) return Missing;
    auto middle = values.begin() + values.size() / 2;
    std::nth_element(values.begin(), middle, values.end());
    if (values.size() % 2) return *middle;
    const double lower = *std::max_element(values.begin(), middle);
    return (lower + *middle) / 2.0;
}

template <typename Sample>
using GapValue = typename std::conditional<std::is_integral<decltype(Sample::time_us)>::value,
                                           std::uint16_t, double>::type;

template <typename T>
T stored_gap(double gap) {
    return static_cast<T>(std::min(gap, static_cast<double>(std::numeric_limits<T>::max())));
}

inline double hann_value(std::size_t index) {
    return 0.5 - 0.5 * std::cos(2.0 * Pi * index / (WindowSize - 1));
}

struct Window {
    std::size_t start;
    std::size_t index;
    double bin_hz;
    double az_mean;
    double adc_mean;
    double az_rms;
    double adc_rms;
};

struct Candidate {
    std::size_t index;
    double f1;
    double features[RawFeatureCount];
};

// Evaluate one direct DFT bin using the Goertzel recurrence. Only the bins used
// by the speed search and order bands are needed. No FFT padding or resampling.
inline double bin_power(const double* signal, std::size_t bin, double normalizer) {
    const double coefficient = 2.0 * std::cos(2.0 * Pi * bin / WindowSize);
    double older = 0;
    double previous = 0;
    for (std::size_t i = 0; i < WindowSize; ++i) {
        const double next = signal[i] + coefficient * previous - older;
        older = previous;
        previous = next;
    }
    const double magnitude = previous * previous + older * older
                           - coefficient * previous * older;
    const double one_sided = bin == 0 || bin == NyquistBin ? 1.0 : 2.0;
    return std::max(0.0, magnitude) * one_sided * normalizer;
}

class Spectrum {
public:
    Spectrum(const double* signal, double bin_hz, double normalizer, void (*service)())
        : signal_(signal), bin_hz_(bin_hz), normalizer_(normalizer), service_(service) {
        reset();
    }

    void reset() {
        computed_ = 0;
        std::fill(cache_, cache_ + NyquistBin + 1, Missing);
    }

    double frequency(std::size_t bin) const { return bin * bin_hz_; }

    double power(std::size_t bin) {
        if (std::isnan(cache_[bin])) {
            if (service_ && computed_++ % 32 == 0) service_();
            cache_[bin] = bin_power(signal_, bin, normalizer_);
        }
        return cache_[bin];
    }

private:
    const double* signal_;
    double bin_hz_;
    double normalizer_;
    void (*service_)();
    unsigned computed_ = 0;
    double cache_[NyquistBin + 1];
};

// Motor speed in turns per second, from the 6X current ripple peak.
inline double estimate_f1(Spectrum& current) {
    std::vector<double> band_power;
    band_power.reserve(static_cast<std::size_t>(
        std::min<double>(NyquistBin, (model::SearchHigh - model::SearchLow) / current.frequency(1))) + 1);
    std::size_t peak = 0;
    double maximum = -1.0;
    for (std::size_t bin = 0; bin <= NyquistBin; ++bin) {
        const double hz = current.frequency(bin);
        if (hz < model::SearchLow || hz > model::SearchHigh) continue;
        const double power = current.power(bin);
        band_power.push_back(power);
        if (bin && bin < NyquistBin && power > maximum &&
            power > current.power(bin - 1) && power >= current.power(bin + 1)) {
            peak = bin;
            maximum = power;
        }
    }
    if (!peak || maximum < 3.0 * median(band_power)) return Missing;

    const double tiny = std::numeric_limits<double>::min();
    const double left = std::log(std::max(tiny, current.power(peak - 1)));
    const double center = std::log(std::max(tiny, current.power(peak)));
    const double right = std::log(std::max(tiny, current.power(peak + 1)));
    const double curvature = left - 2.0 * center + right;
    const double offset = curvature < 0.0 ? 0.5 * (left - right) / curvature : 0.0;
    return (current.frequency(peak) + offset * current.frequency(1)) / 6.0;
}

// log10 of the power within 0.1 orders of one multiple of motor speed.
// Missing above 480 Hz, which for 6X means above 4800 rpm.
inline double order_energy(Spectrum& spectrum, double f1, unsigned order) {
    const double limit = std::min(480.0, spectrum.frequency(NyquistBin));
    if (order * f1 > limit) return Missing;
    const double low = (order - 0.1) * f1;
    const double high = std::min(limit, (order + 0.1) * f1);
    double sum = 0;
    bool available = false;
    for (std::size_t bin = 0; bin <= NyquistBin && spectrum.frequency(bin) <= high; ++bin) {
        if (spectrum.frequency(bin) < low) continue;
        sum += spectrum.power(bin);
        available = true;
    }
    return available ? std::log10(sum + 1e-12) : Missing;
}

// Samples provide time_us, az() and current(). The host uses doubles for the
// recorded CSV values; firmware stores integer sensor readings to save RAM.
template <typename Sample>
bool extract(const Sample* samples, const Window& window, double normalizer,
             Candidate& candidate, void (*service)()) {
    std::vector<double> signal(WindowSize);
    for (std::size_t i = 0; i < WindowSize; ++i) {
        signal[i] = (samples[window.start + i].current() - window.adc_mean) * hann_value(i);
    }
    // Keep one cache off the Arduino loop stack and reuse it for both channels.
    std::unique_ptr<Spectrum> spectrum(new Spectrum(signal.data(), window.bin_hz, normalizer, service));
    candidate.f1 = estimate_f1(*spectrum);
    if (std::isnan(candidate.f1)) return false;
    candidate.index = window.index;
    // Follow health_index.py's SCORE_FEATURES order, including the optional 12X band.
    candidate.features[7] = order_energy(*spectrum, candidate.f1, 6);
    candidate.features[8] = order_energy(*spectrum, candidate.f1, 12);
    candidate.features[9] = window.adc_rms;

    for (std::size_t i = 0; i < WindowSize; ++i) {
        const double centered = samples[window.start + i].az() - window.az_mean;
        signal[i] = centered * hann_value(i);
    }
    spectrum->reset();
    for (unsigned order = 1; order <= 6; ++order) {
        candidate.features[order - 1] = order_energy(*spectrum, candidate.f1, order);
    }
    candidate.features[6] = window.az_rms;
    return true;
}

// Distance of one window from the healthy baseline. Missing features count as normal.
inline WindowScore distances(const Candidate& candidate) {
    double z[model::FeatureCount];
    double euclidean = 0;
    double mahalanobis = 0;
    for (std::size_t i = 0; i < model::FeatureCount; ++i) {
        const double value = candidate.features[model::FeatureIndices[i]];
        z[i] = std::isnan(value) ? 0.0 : (value - model::Mu[i]) / model::Sigma[i];
        euclidean += z[i] * z[i];
    }
    for (std::size_t i = 0; i < model::FeatureCount; ++i) {
        for (std::size_t j = 0; j < model::FeatureCount; ++j) {
            mahalanobis += z[i] * model::Precision[i][j] * z[j];
        }
    }
    return {candidate.index, std::sqrt(euclidean),
            std::sqrt(std::max(0.0, mahalanobis)), 60.0 * candidate.f1};
}

// Score a whole capture: split into windows, reject bad ones, then decide the verdict.
template <typename Sample>
Result score(const Sample* samples, std::size_t count, std::size_t max_windows,
             void (*service)() = nullptr, ModelFeatures* kept_features = nullptr,
             std::size_t feature_capacity = 0) {
    Result result;
    double first = Missing;
    double previous = Missing;
    double usual_spacing;
    {
        // Firmware stores intervals as saturated 16-bit microseconds.
        std::vector<GapValue<Sample>> spacing;
        spacing.reserve(count);
        for (std::size_t i = 0; i < count; ++i) {
            const double time = samples[i].time_us;
            if (!std::isfinite(time)) continue;
            if (std::isnan(first)) first = time;
            const double gap = time - previous;
            if (gap > 0 && std::isfinite(gap)) spacing.push_back(stored_gap<GapValue<Sample>>(gap));
            previous = time;
        }
        usual_spacing = median(spacing);
    }
    if (!std::isfinite(usual_spacing)) return result;

    std::size_t settled = 0;
    while (settled < count) {
        const double time = samples[settled].time_us;
        if (std::isfinite(time) && time >= first + SettlingUs) break;
        ++settled;
    }

    std::vector<Window> windows;
    std::vector<double> az_rms;
    std::vector<GapValue<Sample>> gaps;
    gaps.reserve(WindowSize - 1);
    const std::size_t total = std::min(max_windows, (count - settled) / WindowSize);
    for (std::size_t index = 0; index < total; ++index) {
        const std::size_t start = settled + index * WindowSize;
        gaps.clear();
        bool valid = true;
        double az_mean = 0;
        double adc_mean = 0;
        for (std::size_t i = 0; i < WindowSize; ++i) {
            const auto& sample = samples[start + i];
            const double time = sample.time_us;
            if (!std::isfinite(time) || !std::isfinite(sample.az()) ||
                !std::isfinite(sample.current())) valid = false;
            if (i) {
                const double gap = time - samples[start + i - 1].time_us;
                // Check the actual gap before narrowing, so skipped samples still reject the window.
                if (gap > 0 && gap <= 1.5 * usual_spacing) {
                    gaps.push_back(stored_gap<GapValue<Sample>>(gap));
                } else {
                    valid = false;
                }
            }
            az_mean += sample.az();
            adc_mean += sample.current();
        }
        if (!valid) {
            ++result.gaps;
            continue;
        }
        az_mean /= WindowSize;
        adc_mean /= WindowSize;
        double az_variance = 0;
        double adc_variance = 0;
        for (std::size_t i = 0; i < WindowSize; ++i) {
            const double az = samples[start + i].az() - az_mean;
            const double adc = samples[start + i].current() - adc_mean;
            az_variance += az * az;
            adc_variance += adc * adc;
        }
        const double az_r = std::sqrt(az_variance / WindowSize);
        const double adc_r = std::sqrt(adc_variance / WindowSize);
        windows.push_back({start, index + 1, 1.0 / (WindowSize * (median(gaps) / 1e6)),
                           az_mean, adc_mean, az_r, adc_r});
        az_rms.push_back(az_r);
    }

    std::vector<GapValue<Sample>>().swap(gaps);
    if (windows.empty()) return result;
    const double usual_rms = median(az_rms);
    double energy = 0;
    for (std::size_t i = 0; i < WindowSize; ++i) {
        const double hann = hann_value(i);
        energy += hann * hann;
    }
    std::vector<Candidate> candidates;
    std::vector<double> speeds;
    for (const auto& window : windows) {
        if (window.az_rms > 2.0 * usual_rms) {
            ++result.knocks;
            continue;
        }
        Candidate candidate;
        if (!extract(samples, window, 1.0 / (WindowSize * energy), candidate, service)) {
            ++result.unclear;
            continue;
        }
        speeds.push_back(candidate.f1);
        candidates.push_back(candidate);
    }
    if (candidates.empty()) {
        if (result.unclear) result.verdict = Verdict::NoSpeed;
        return result;
    }

    const double usual_speed = median(speeds);
    std::vector<double> euclidean, mahalanobis, rpm;
    std::size_t alarms = 0;
    for (const auto& candidate : candidates) {
        if (!(0.97 * usual_speed <= candidate.f1 && candidate.f1 <= 1.03 * usual_speed)) {
            ++result.off_speed;
            continue;
        }
        const auto value = distances(candidate);
        const auto kept = result.windows.size();
        if (kept_features && kept < feature_capacity) {
            for (std::size_t i = 0; i < model::FeatureCount; ++i) {
                kept_features[kept][i] = candidate.features[model::FeatureIndices[i]];
            }
        }
        result.windows.push_back(value);
        euclidean.push_back(value.euclidean);
        mahalanobis.push_back(value.mahalanobis);
        rpm.push_back(value.rpm);
        if (value.mahalanobis > model::MahalanobisThreshold) ++alarms;
    }
    if (result.windows.empty()) return result;
    result.euclidean = median(euclidean);
    result.mahalanobis = median(mahalanobis);
    result.rpm = median(rpm);
    result.verdict = result.mahalanobis > model::MahalanobisThreshold ||
                     alarms * 2 > result.windows.size() ? Verdict::Unhealthy : Verdict::Healthy;
    return result;
}

}  // namespace health
