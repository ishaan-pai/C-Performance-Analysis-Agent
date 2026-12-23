# answer key/

Reference optimized versions of the five programs in `C++/`, one fix per
anti-pattern. These are the grading baseline for whatever the agent writes into
`C++/fixed/` — the agent is not meant to read them.

| file | anti-pattern | fix |
|---|---|---|
| `01_vector_no_reserve.cpp` | `push_back` of 20M ints with no `reserve()` | `v.reserve(n)` before the loop |
| `02_pass_by_value.cpp` | `Matrix` (~33 KB) taken by value, 200k calls | take by `const Matrix&` |
| `03_2d_array_wrong_order.cpp` | `vector<vector<double>>` scanned column-major | one flat `vector<double>`, row-major scan |
| `04_endl_in_loop.cpp` | `std::endl` (so a flush) per line, 200k lines | newline character instead |
| `05_map_vs_unordered_map.cpp` | `std::map<std::string,int>`, 2M `find()` | `std::unordered_map` + `reserve()` |

Each file keeps the original's stdout contract (same count lines, same
`checksum:`, same `*_ms` metric name) and brackets the same timed region, so
`run_benchmarks.py` parses them unchanged and the numbers compare directly
against the baselines in `benchmarks.txt`.
