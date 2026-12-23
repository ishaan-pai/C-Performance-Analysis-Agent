// Anti-pattern: std::endl in a tight loop forces a stream flush every
// iteration, turning buffered writes into (effectively) one syscall per
// line. Fix: use '\n' instead of std::endl, enlarge the stream buffer so
// writes batch into fewer syscalls, and format each line directly into a
// char buffer (avoiding iostream's per-token formatting overhead) before
// a single write() call per line.
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <fstream>
#include <iostream>
#include <vector>

int main() {
    const int lines = 200000;
    const char* path = "endl_in_loop_output.txt";

    std::ofstream out(path, std::ios::binary);
    if (!out) {
        std::cerr << "failed to open " << path << '\n';
        return 1;
    }
    std::vector<char> iobuf(1 << 20);
    out.rdbuf()->pubsetbuf(iobuf.data(), iobuf.size());

    const auto start = std::chrono::steady_clock::now();
    char line[64];
    for (int i = 0; i < lines; ++i) {
        int len = std::snprintf(line, sizeof(line), "record %d value %d\n", i, (i * 17 % 1000));
        out.write(line, len);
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
