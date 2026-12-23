// FIX: two changes, both about memory layout.
//   1. One flat vector<double> instead of vector<vector<double>>: 4096 separate
//      row allocations become a single contiguous block.
//   2. Row-major traversal (r outer, c inner), so the scan walks memory in
//      ascending address order instead of striding one row (32 KB) per step and
//      missing cache on every access.
// Every cell is 1.5, so the checksum is unchanged by the new summation order.
#include <chrono>
#include <cstddef>
#include <iomanip>
#include <iostream>
#include <vector>

int main() {
    const std::size_t rows = 4096;
    const std::size_t cols = 4096;

    std::vector<double> grid(rows * cols, 1.5);

    const auto start = std::chrono::steady_clock::now();
    double sum = 0.0;
    for (std::size_t r = 0; r < rows; ++r) {
        const double* row = &grid[r * cols];
        for (std::size_t c = 0; c < cols; ++c) {
            sum += row[c];
        }
    }
    const auto end = std::chrono::steady_clock::now();

    const double ms = std::chrono::duration<double, std::milli>(end - start).count();
    std::cout << std::setprecision(17);
    std::cout << "cells: " << rows * cols << '\n';
    std::cout << "checksum: " << sum << '\n';
    std::cout << "traverse_ms: " << ms << '\n';
    return 0;
}
