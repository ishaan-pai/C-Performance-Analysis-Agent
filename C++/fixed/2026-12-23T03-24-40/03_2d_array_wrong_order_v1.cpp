// Anti-pattern: column-major traversal of a row-major std::vector<vector<double>>
// causes a cache miss on every access (stride = cols*sizeof(double)).
// Fix: swap loop order to iterate row-major (r outer, c inner), matching memory layout.
#include <chrono>
#include <cstddef>
#include <iomanip>
#include <iostream>
#include <vector>

int main() {
    const std::size_t rows = 4096;
    const std::size_t cols = 4096;

    std::vector<std::vector<double> > grid(rows, std::vector<double>(cols, 1.5));

    const auto start = std::chrono::steady_clock::now();
    double sum = 0.0;
    for (std::size_t r = 0; r < rows; ++r) {
        for (std::size_t c = 0; c < cols; ++c) {
            sum += grid[r][c];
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
