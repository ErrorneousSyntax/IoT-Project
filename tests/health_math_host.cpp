#include "health_math.h"

#include <cstdint>
#include <cstdlib>
#include <iomanip>
#include <iostream>
#include <limits>
#include <string>
#include <vector>

#ifdef HEALTH_INTEGER_TIMESTAMPS
using Timestamp = std::uint32_t;
#else
using Timestamp = double;
#endif

struct Sample {
    Timestamp time_us;
    double vibration;
    double adc;

    double az() const { return vibration; }
    double current() const { return adc; }
};

int main(int argc, char** argv) {
    const auto max_windows = argc == 2 ? std::strtoul(argv[1], nullptr, 10)
                                       : std::numeric_limits<std::size_t>::max();
    std::vector<Sample> samples;
    std::string time, az, adc;
    while (std::cin >> time >> az >> adc) {
        samples.push_back({static_cast<Timestamp>(std::strtod(time.c_str(), nullptr)),
                           std::strtod(az.c_str(), nullptr),
                           std::strtod(adc.c_str(), nullptr)});
    }
    const auto result = health::score(samples.data(), samples.size(), max_windows);
    std::cout << std::setprecision(17);
    std::cout << health::verdict_name(result.verdict) << ' '
              << result.euclidean << ' ' << result.mahalanobis << ' ' << result.rpm << ' '
              << result.gaps << ' ' << result.knocks << ' ' << result.unclear << ' '
              << result.off_speed << '\n';
    for (const auto& row : result.windows) {
        std::cout << row.index << ' ' << row.euclidean << ' '
                  << row.mahalanobis << ' ' << row.rpm << '\n';
    }
}
