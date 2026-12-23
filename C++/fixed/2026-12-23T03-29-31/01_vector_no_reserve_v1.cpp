// Anti-pattern: push_back without reserve causes repeated reallocations/copies
// as the vector grows. Fix: reserve(n) up front so capacity is allocated once.
#include <chrono>
#include <cstddef>
#include <iostream>
#include <vector>

std::vector<int> build(std::size_t n) {
    std::vector<int> v;
    v.reserve(n);
    for (std::size_t i = 0; i < n; ++i) {
        v.push_back(static_cast<int>(i * 3 % 7));
    }
    return v;
}

int main() {
    const std::size_t n = 20000000;
    const auto start = std::chrono::steady_clock::now();
    std::vector<int> v = build(n);
    const auto end = std::chrono::steady_clock::now();

    long long sum = 0;
    for (std::size_t i = 0; i < v.size(); ++i) {
        sum += v[i];
    }

    const double ms = std::chrono::duration<double, std::milli>(end - start).count();
    std::cout << "elements: " << v.size() << '\n';
    std::cout << "checksum: " << sum << '\n';
    std::cout << "build_ms: " << ms << '\n';
    return 0;
}
