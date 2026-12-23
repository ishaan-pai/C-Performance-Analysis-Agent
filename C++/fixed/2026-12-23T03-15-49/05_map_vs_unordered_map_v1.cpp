// Anti-pattern: std::map (O(log n) red-black tree lookups with string comparisons)
// used for a huge number of point lookups by exact key. Fix: use std::unordered_map,
// which gives O(1) average-time hashed lookups and is a much better fit here since we
// only ever need exact-match "find", never ordered traversal.
#include <chrono>
#include <cstdint>
#include <iostream>
#include <string>
#include <unordered_map>

int main() {
    const std::uint64_t keys = 400000;
    const std::uint64_t lookups = 2000000;

    std::unordered_map<std::string, int> table;
    table.reserve(keys * 2);
    for (std::uint64_t i = 0; i < keys; ++i) {
        table.insert(std::make_pair("key_" + std::to_string(i), static_cast<int>(i)));
    }

    const auto start = std::chrono::steady_clock::now();
    std::int64_t found = 0;
    for (std::uint64_t i = 0; i < lookups; ++i) {
        const std::string probe = "key_" + std::to_string(i * 7919 % keys);
        std::unordered_map<std::string, int>::const_iterator it = table.find(probe);
        if (it != table.end()) {
            found += it->second;
        }
    }
    const auto end = std::chrono::steady_clock::now();

    const double ms = std::chrono::duration<double, std::milli>(end - start).count();
    std::cout << "keys: " << table.size() << '\n';
    std::cout << "lookups: " << lookups << '\n';
    std::cout << "checksum: " << found << '\n';
    std::cout << "lookup_ms: " << ms << '\n';
    return 0;
}
