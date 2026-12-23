// FIX: std::unordered_map instead of std::map. Lookups go from O(log n) with
// ~19 string comparisons down a red-black tree (each one a pointer chase into a
// separately allocated node) to one hash plus, typically, one comparison.
// reserve() sizes the bucket array up front so the fill does not rehash.
//
// Left deliberately unchanged: the probe string is still built inside the timed
// loop, exactly as in the original, so both versions measure the same work.
#include <chrono>
#include <cstdint>
#include <iostream>
#include <string>
#include <unordered_map>

int main() {
    const std::uint64_t keys = 400000;
    const std::uint64_t lookups = 2000000;

    std::unordered_map<std::string, int> table;
    table.reserve(static_cast<std::size_t>(keys));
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
