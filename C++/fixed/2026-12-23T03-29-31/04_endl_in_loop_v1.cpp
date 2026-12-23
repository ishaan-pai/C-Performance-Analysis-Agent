// Anti-pattern: std::endl in a tight loop forces a stream flush every
// iteration, turning buffered writes into (effectively) one syscall per
// line. Fix: use '\n' for the line terminator and let the stream's own
// buffering batch the writes; flush once at the end via close().
#include <chrono>
#include <cstdint>
#include <fstream>
#include <iostream>

int main() {
    const int lines = 200000;
    const char* path = "endl_in_loop_output.txt";

    std::ofstream out(path, std::ios::binary);
    if (!out) {
        std::cerr << "failed to open " << path << '\n';
        return 1;
    }

    const auto start = std::chrono::steady_clock::now();
    for (int i = 0; i < lines; ++i) {
        out << "record " << i << " value " << (i * 17 % 1000) << '\n';
    }
    out.close();
    const auto end = std::chrono::steady_clock::now();

    std::ifstream in(path, std::ios::binary);
    if (!in) {
        std::cerr << "failed to reopen " << path << '\n';
        return 1;
    }

    std::uint64_t hash = 14695981039346656037ULL;
    std::uint64_t bytes = 0;
    char buffer[65536];
    while (in.read(buffer, sizeof(buffer)) || in.gcount() > 0) {
        const std::streamsize got = in.gcount();
        for (std::streamsize j = 0; j < got; ++j) {
            hash ^= static_cast<unsigned char>(buffer[j]);
            hash *= 1099511628211ULL;
        }
        bytes += static_cast<std::uint64_t>(got);
    }
    in.close();

    if (bytes == 0) {
        std::cerr << "wrote nothing to " << path << '\n';
        return 1;
    }

    const double ms = std::chrono::duration<double, std::milli>(end - start).count();
    std::cout << "lines: " << lines << '\n';
    std::cout << "bytes: " << bytes << '\n';
    std::cout << "checksum: " << hash << '\n';
    std::cout << "write_ms: " << ms << '\n';
    return 0;
}
