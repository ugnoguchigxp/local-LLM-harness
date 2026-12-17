// Reproduce the native worker's first 128 frames for both seed-42 voices.
// std::normal_distribution would give a different sequence across libraries.
#include <cmath>
#include <cstdio>
#include <random>

int main() {
    std::mt19937_64 generator(42);
    auto uniform = [&]() { return ((generator() >> 11) + 1.0) * 0x1.0p-53; };
    for (int i = 0; i < 128 * 32 / 2; ++i) {
        const double radius = std::sqrt(-2.0 * std::log(uniform()));
        const double angle = 6.283185307179586 * uniform();
        const float samples[] = {
            static_cast<float>(radius * std::cos(angle)),
            static_cast<float>(radius * std::sin(angle)),
        };
        if (std::fwrite(samples, sizeof(float), 2, stdout) != 2) return 1;
    }
    return std::fflush(stdout) == 0 ? 0 : 1;
}
