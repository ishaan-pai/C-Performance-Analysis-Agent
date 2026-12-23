# C++ Performance Analysis Agent

An AI agent that takes a slow C++ program, finds the performance problem, and writes a faster version. Nothing it claims is taken on trust: the harness compiles, runs and times every attempt itself, checks that the output is still correct, and only accepts a solution that is both correct and measurably faster.

## Results

Three independent sessions over five benchmark programs, each session starting from scratch with no access to earlier attempts. **15/15 solved.**

| Program | Anti-pattern | Original (median) | Speedup, runs 1 / 2 / 3 |
|---|---|---|---|
| `01_vector_no_reserve` | `push_back` 20M ints without `reserve()` | ~190 ms | 2.7x / 2.9x / 2.6x |
| `02_pass_by_value` | ~33 KB struct passed by value 200k times | ~110 ms | 24x / 25x / 27x |
| `03_2d_array_wrong_order` | column-major scan of a 4096x4096 grid | ~110 ms | 8.6x / 8.0x / 8.5x |
| `04_endl_in_loop` | `std::endl` flushing on every one of 200k lines | ~215 ms | 11x / 12x / 12x |
| `05_map_vs_unordered_map` | 2M string lookups in a `std::map` | ~1600 ms | 3.5x / 3.6x / 3.5x |

Each session took 16-42 seconds per problem, usually 3 tool-use rounds. Full per-run records are in [`runs/`](runs/), and [`runs/index.txt`](runs/index.txt) has the one-line summary of every session.

Measured on an AMD Ryzen 5 5600X, GCC 15.2 in WSL2 Ubuntu, `-std=c++17 -O2`, median of 10 runs.

These five programs are well-known textbook anti-patterns, so the interesting part of the project is less "can a model spot a missing `reserve()`" and more the harness around it: verifying correctness automatically, measuring speed in a way that survives noise, and making it impossible for the agent to fake a result.

## How it works

The agent is a loop around a language model (Claude, via the Anthropic API):

```
          goal: "make C++/03_... faster"
                      |
                      v
   +------------> model decides what to do next
   |                  |
   |                  v
   |        tool call (read / compile / run / write)
   |                  |
   |                  v
   |        harness runs the tool; after every write it
   |        verifies the solution itself (see below)
   |                  |
   +---- result ------+
                      |
            model says it's done, or turn limit hit
                      |
                      v
          session recorded to runs/<session>/<problem>.json
```

The model only ever produces text. It asks for tools by name; the Python harness decides whether to run them and sends back the result. Errors (a compile failure, a blocked path, a bad argument) come back as data the model can read and react to, not as crashes.

### Tools

| Tool | What it does |
|---|---|
| `readFile` | Read a source file or an expected-output file |
| `compileFile` | Compile with `g++ -O2` and return any errors |
| `runFile` | Compile and run a program 1-10 times; returns output, checksum, every run's timing and the median |
| `writeFile` | Save a new version to the session's folder in `C++/fixed/` |

### The verification gate

After every successful `writeFile`, the harness (not the model) does the following:

1. Compiles and runs the new version.
2. Normalizes the output the same way CI does (drops timing lines) and diffs it against `C++/expected/<problem>.txt`. Any difference means the answer changed, and the write is returned as an error.
3. Benchmarks the new version against the original over 10 runs.
4. Benchmarks a hand-written reference solution from `C++/answer key/` and uses its median as the target.

A solution passes only if all three hold:

- the output matches exactly,
- it is at least **5% faster** than the original (anything smaller is run-to-run noise),
- it is within **15%** of the reference solution's time.

If it falls short, the model is told the target time and a general hint about where to look (memory layout, copies, container and I/O cost), never the fix itself, and it keeps working.

### Keeping the agent honest

An agent being graded on speed has obvious ways to cheat: shrink the problem, move work outside the timer, hard-code the checksum, copy a known answer. The harness closes those off:

- **Writes go to one place only.** The agent can create new files in its session folder under `C++/fixed/`, named `<number>_<name>_v<version>.cpp`. It cannot modify the originals, the expected outputs, the answer key, the benchmark script, the CI config or its own harness, and it cannot overwrite an earlier version.
- **Some things are unreadable.** The answer key, `runs/`, other sessions' folders, `.env`, `.git/` and `.venv/` are all blocked. The harness can time the answer key; the agent can't open it.
- **Hidden parameters are stripped.** Tool arguments are filtered to the keys each tool's schema declares, so the model can't pass internal flags.
- **Output is checked, not just the checksum.** The full program output is compared, so cutting the iteration count (`lookups: 20000` instead of `2000000`) fails even if the code looks plausible. Example 04 also hashes the file it writes, so skipping the writes fails too.
- **The system prompt forbids** shrinking the timed region or the problem size, and the checks above enforce it regardless.
- **Sessions are isolated.** Each run gets a fresh folder and can't see earlier attempts, so repeated runs measure the model's problem solving, not its memory.

### Measuring speed

Timings on a desktop machine move around: the same unchanged binary measured five times gave medians from 66 to 71 ms (about 7%). The project deals with that by:

- taking the **median of 10 runs** rather than a single run,
- requiring a **5% minimum** improvement so noise can't count as a win,
- setting the reference tolerance at **15%**, above the measured noise floor,
- building and running inside the WSL Linux filesystem rather than through `/mnt/c`, which is much slower for file I/O (it matters for example 04).

Benchmarks should be run with nothing else heavy going on, and never two at the same time.

## Project layout

```
C++/
  01_vector_no_reserve.cpp ... 05_map_vs_unordered_map.cpp   the slow originals
  expected/        correct output for each program (timing lines excluded)
  answer key/      hand-written reference solutions (hidden from the agent)
  fixed/<session>/ the agent's solutions, one folder per session
agent/
  loop.py          the agent loop and CLI
  tools.py         tool definitions, sandbox rules and the verification gate
runs/
  <session>/<problem>.json   full record of each session
  index.txt                  one line per session
run_benchmarks.py  times originals and/or solutions, appends to benchmarks.txt
benchmarks.txt     benchmark log
.github/workflows/ci.yml     checks every original still produces its expected output
```

## Running it

### Requirements

- Python 3.10+
- An Anthropic API key ([console.anthropic.com](https://console.anthropic.com)). Usage is pay-as-you-go.
- A Linux `g++`:
  - **Windows:** WSL2 with Ubuntu. The scripts detect Windows and do all compiling and running inside WSL automatically. MinGW is not supported (old MinGW builds are 32-bit and give different results).
  - **Linux:** your system `g++` (GCC 9 or newer).

### Setup

**Windows (with WSL)**

Install Ubuntu and the compiler, once:

```powershell
wsl --install -d Ubuntu
```

Then inside Ubuntu:

```bash
sudo apt update && sudo apt install -y build-essential
```

Back in PowerShell, from the project folder:

```powershell
git clone https://github.com/ishaan-pai/C-Performance-Analysis-Agent.git
cd C-Performance-Analysis-Agent
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

**Linux**

```bash
git clone https://github.com/ishaan-pai/C-Performance-Analysis-Agent.git
cd C-Performance-Analysis-Agent
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Then open `.env` and put your key after `ANTHROPIC_API_KEY=`. The file is gitignored, and the agent can't read it. A real `ANTHROPIC_API_KEY` environment variable takes precedence over `.env`.

### Run the agent

```bash
python -m agent.loop 01        # one problem, by number or part of its name
python -m agent.loop all       # all five, one session folder for the batch
```

Useful options:

| Option | Default | Meaning |
|---|---|---|
| `--model` | `claude-sonnet-5` | Model to use |
| `--effort` | `high` | `low`, `medium`, `high`, `xhigh` or `max` |
| `--max-turns` | `30` | Tool-use rounds before giving up |
| `--verify-runs` | `10` | Runs per measurement in the verification gate |
| `--session NAME` | new timestamp | Write to `C++/fixed/NAME` instead of a new folder |
| `--quiet` | off | Only print the final report |

The console prints each tool call and one verification line per write, for example:

```
writeFile(path="C++/fixed/.../05_map_vs_unordered_map_v1.cpp") -> ok
  verify: correct, 405.3 ms median (lookup_ms), 3.5x vs original
```

When the session ends, the record is in `runs/<session>/` and a summary line is added to `runs/index.txt`.

### Run the benchmarks

```bash
python run_benchmarks.py --only originals     # baseline for the slow programs
python run_benchmarks.py --only fixed         # the most recent session's solutions
python run_benchmarks.py --only fixed --session 2026-12-23T03-15-49
```

Results are appended to `benchmarks.txt`. Other options: `--runs` (default 10), `--version best|latest|all|N` for which solution version to record, `--dry-run` to print instead of appending. If a solution's checksum doesn't match the expected output, the entry is marked `WRONG` so a fast wrong answer can't be read as a win.

### Run records

Each `runs/<session>/<problem>.json` holds the settings used, the prompt, every tool call, every attempt with its correctness and timings, the model's final report, why the session stopped, and token usage (so you can see what a run cost). Written code isn't duplicated there; each attempt points at its file in `C++/fixed/`.

### CI

GitHub Actions compiles every original on Ubuntu on each push and checks its output against `C++/expected/`. It checks correctness only. Shared CI runners are too noisy for timing, so benchmarks are run locally.

## Limitations

- The five programs each have one known anti-pattern with a well-known fix. They test the harness more than the model.
- Results depend on the machine; the speedups above are from one desktop and will differ elsewhere.
- Programs that run in tens of milliseconds sit close to the noise floor, so pass/fail near the 15% boundary carries some uncertainty.

## Next steps

- Harder problems: several issues mixed together, or cases where the obvious fix isn't the best one.
- A profiler tool (`perf`) so the agent finds the hot spot itself instead of being handed a single small program.
- Pointing it at a real open-source C++ codebase with no answer key.

## License

MIT. See [LICENSE](LICENSE).
