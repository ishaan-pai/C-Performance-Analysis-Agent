// Anti-pattern: trace() took Matrix by value, copying a large struct
// (array<double,4096> + string + vector<int>) on every call.
// Fix: pass by const reference to avoid the per-call deep copy.
#include <array>
#include <chrono>
#include <cstddef>
#include <iomanip>
#include <iostream>
#include <string>
#include <vector>

struct Matrix {
    std::array<double, 4096> data;
    std::string label;
    std::vector<int> tags;

    Matrix() : label("payload-object-with-a-reasonably-long-name"), tags(256, 1) {
        for (std::size_t i = 0; i < data.size(); ++i) {
            data[i] = static_cast<double>(i) * 0.5;
        }
    }
};

double trace(const Matrix& m) {
    double total = 0.0;
    for (std::size_t i = 0; i < 64; ++i) {
        total += m.data[i * 64 + i];
    }
    return total + static_cast<double>(m.label.size() + m.tags.size());
}

int main() {
    const int iterations = 200000;
    Matrix m;

    const auto start = std::chrono::steady_clock::now();
    double acc = 0.0;
    for (int i = 0; i < iterations; ++i) {
        acc += trace(m);
    }
    const auto end = std::chrono::steady_clock::now();

    const double ms = std::chrono::duration<double, std::milli>(end - start).count();
    std::cout << std::setprecision(17);
    std::cout << "iterations: " << iterations << '\n';
    std::cout << "checksum: " << acc << '\n';
    std::cout << "call_ms: " << ms << '\n';
    return 0;
}
