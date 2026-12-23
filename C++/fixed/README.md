# fixed/

Output directory for the agent. It is the **only** directory the agent can write
to — `agent/tools.py` enforces that, along with the filename shape below.

## Filename convention

    {problem number}_{problem name}_v{solution version}.cpp

The number and name must match an original program in `C++/` exactly; the
version starts at 1 and increments per attempt:

    C++/01_vector_no_reserve.cpp  ->  C++/fixed/01_vector_no_reserve_v1.cpp
                                      C++/fixed/01_vector_no_reserve_v2.cpp

A new version is preferred over overwriting, so attempts stay comparable against
each other and against the baselines in `benchmarks.txt`.

## Contract for every file here

- Same stdout as the original except the timing line: the same count lines and
  the same `checksum:` value as `C++/expected/<name>.txt`.
- The original's metric name (`build_ms`, `call_ms`, `traverse_ms`, `write_ms`,
  `lookup_ms`) on its own line, so `run_benchmarks.py` can parse it.
- `steady_clock` brackets the same logical work as the original — the measured
  region is not shrunk and the problem size is not reduced.
- Self-contained standard C++17.

Reference solutions live in `C++/answer key/` — for grading the agent's output.
It is read-only to the agent, as are the originals and the snapshots.
