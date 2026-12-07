#pragma once

#include <algorithm>
#include <cmath>
#include <cstddef>
#include <limits>
#include <utility>
#include <vector>

#include "model.h"

namespace health {

constexpr std::size_t WindowSize = 2000;
constexpr std::size_t NyquistBin = WindowSize / 2;
constexpr std::size_t RawFeatureCount = 11;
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

inline double estimate_f1(Spectrum& current) {
    std::vector<double> band_power;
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
bool extract(const Sample* samples, const Window& window, const double* hann,
             double normalizer, Candidate& candidate, void (*service)()) {
    std::vector<double> az(WindowSize), adc(WindowSize);
    double fourth = 0;
    for (std::size_t i = 0; i < WindowSize; ++i) {
        const double centered = samples[window.start + i].az() - window.az_mean;
        az[i] = centered * hann[i];
        adc[i] = (samples[window.start + i].current() - window.adc_mean) * hann[i];
        if (window.az_rms != 0.0) {
            const double z = centered / window.az_rms;
            fourth += (z * z) * (z * z);
        }
    }
    // Cache allocation is on the heap so Arduino's loop task stack stays small.
    std::vector<Spectrum> spectra;
    spectra.reserve(2);
    spectra.emplace_back(az.data(), window.bin_hz, normalizer, service);
    spectra.emplace_back(adc.data(), window.bin_hz, normalizer, service);
    candidate.f1 = estimate_f1(spectra[1]);
    if (std::isnan(candidate.f1)) return false;
    candidate.index = window.index;
    for (unsigned order = 1; order <= 6; ++order) {
        candidate.features[order - 1] = order_energy(spectra[0], candidate.f1, order);
    }
    candidate.features[6] = window.az_rms;
    candidate.features[7] = fourth / WindowSize;
    candidate.features[8] = order_energy(spectra[1], candidate.f1, 6);
    candidate.features[9] = order_energy(spectra[1], candidate.f1, 12);
    candidate.features[10] = window.adc_rms;
    return true;
}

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

template <typename Sample>
Result score(const Sample* samples, std::size_t count, std::size_t max_windows,
             void (*service)() = nullptr) {
    Result result;
    double first = Missing;
    double previous = Missing;
    double usual_spacing;
    {
        // Keep the embedded scratch array at the same width as its timestamps.
        std::vector<decltype(Sample::time_us)> spacing;
        spacing.reserve(count);
        for (std::size_t i = 0; i < count; ++i) {
            const double time = samples[i].time_us;
            if (!std::isfinite(time)) continue;
            if (std::isnan(first)) first = time;
            if (time > previous) spacing.push_back(time - previous);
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
    std::vector<double> gaps;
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
                if (!(gap > 0 && gap <= 1.5 * usual_spacing)) valid = false;
                gaps.push_back(gap);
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

    if (windows.empty()) return result;
    const double usual_rms = median(az_rms);
    std::vector<double> hann(WindowSize);
    double energy = 0;
    for (std::size_t i = 0; i < WindowSize; ++i) {
        hann[i] = 0.5 - 0.5 * std::cos(2.0 * Pi * i / (WindowSize - 1));
        energy += hann[i] * hann[i];
    }
    std::vector<Candidate> candidates;
    std::vector<double> speeds;
    for (const auto& window : windows) {
        if (window.az_rms > 2.0 * usual_rms) {
            ++result.knocks;
            continue;
        }
        Candidate candidate;
        if (!extract(samples, window, hann.data(), 1.0 / (WindowSize * energy), candidate, service)) {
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
