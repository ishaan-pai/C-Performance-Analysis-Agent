#!/usr/bin/env python3
"""The tools the agent gets: readFile, compileFile, runFile, writeFile.

Each tool is a pair: a JSON schema in TOOLS (handed to the Messages API) and a
Python function that executes it. dispatch() maps one to the other.

Every function returns a JSON-serializable dict and never raises on ordinary
failure (missing file, compile error, blocked path) - the failure is data the
model is meant to read and act on. "ok" says which happened.

Compilation reuses the toolchain classes from run_benchmarks.py, so on Windows
the agent compiles inside the same WSL distro the benchmarks are measured in,
not MinGW.
"""

import atexit
import contextlib
import difflib
import re
import shutil
import statistics
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from run_benchmarks import (  # noqa: E402
    CHECKSUM_RE,
    METRIC_RE,
    ON_WINDOWS,
    BenchmarkError,
    NativeToolchain,
    WslToolchain,
)

ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = ROOT / "C++"
FIXED_DIR = TESTS_DIR / "fixed"
EXPECTED_DIR = TESTS_DIR / "expected"
ANSWER_KEY_DIR = TESTS_DIR / "answer key"
FIXED_REL = FIXED_DIR.relative_to(ROOT).as_posix()

MAX_READ_BYTES = 1_000_000
MAX_WRITE_BYTES = 1_000_000
MAX_RUNS = 10
RUN_TIMEOUT = 600.0

MIN_SPEEDUP = 1.05

# Repeated 10-run medians of one unchanged binary drift by up to ~7% on this
# machine, so "as fast as the reference" has to allow more than that or the
# reference solution itself would fail the check.
TARGET_TOLERANCE = 1.15

METRIC_LINE_RE = re.compile(r"^\s*[A-Za-z_][A-Za-z0-9_]*_ms\s*:")

WRITE_DENY = (
    "agent",
    "runs",
    "C++/expected",
    "C++/answer key",
    ".github",
    ".git",
)
WRITE_DENY_FILES = (
    "run_benchmarks.py",
    "benchmarks.txt",
)

SESSION = None
SESSION_STAMP = "%Y-%m-%dT%H-%M-%S"


def start_session(name=None):
    """Open a solution folder for this run and make it the only writable one."""
    global SESSION
    SESSION = FIXED_DIR / (name or datetime.now().strftime(SESSION_STAMP))
    SESSION.mkdir(parents=True, exist_ok=True)
    return SESSION


def session_name():
    return SESSION.name if SESSION else None


def session_rel():
    return SESSION.relative_to(ROOT).as_posix() if SESSION else FIXED_REL


def _read_rules():
    rules = [(TESTS_DIR, ".cpp"), (EXPECTED_DIR, ".txt")]
    if SESSION is not None:
        rules.append((SESSION, ".cpp"))
    return rules

# C++/fixed/<NN>_<problem_name>_v<N>.cpp - e.g. 01_vector_no_reserve_v1.cpp
SOLUTION_RE = re.compile(r"^(\d{2,})_([a-z0-9]+(?:_[a-z0-9]+)*)_v(\d+)\.cpp$")


TOOLS = [
    {
        "name": "readFile",
        "description": (
            "Read a UTF-8 text file. Three kinds of file are readable and nothing "
            "else in the repository is: the test programs ('C++/*.cpp'), the "
            "solutions you write in THIS session's folder, and the expected outputs "
            "('C++/expected/*.txt'). Your session folder is named in the task you "
            "were given; earlier sessions' folders are other people's work and are "
            "blocked. Paths are relative to the repository root, e.g. "
            "'C++/01_vector_no_reserve.cpp'. Pass one of those three directories to "
            "list what it holds. Use startLine and endLine for part of a large file."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Repository-relative path to the file to read.",
                },
                "startLine": {
                    "type": "integer",
                    "description": "1-based first line to return. Omit to start at line 1.",
                },
                "endLine": {
                    "type": "integer",
                    "description": "1-based last line to return, inclusive. Omit to read to EOF.",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "compileFile",
        "description": (
            "Compile one C++ source file with the project's benchmark toolchain "
            "(g++ -std=c++17 -O2 by default; inside WSL when running on Windows, "
            "matching how benchmarks.txt was measured). Use it to check that an "
            "optimized rewrite still builds, and to read the compiler diagnostics "
            "when it does not. The binary is built into a scratch directory and "
            "is not executed - this tool reports whether the code compiles, not "
            "how fast it runs."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "Repository-relative path to the .cpp file to compile: a "
                        "test program, or one of your own solutions in this "
                        "session's folder."
                    ),
                },
                "std": {
                    "type": "string",
                    "description": "Language standard without the -std= prefix. Default 'c++17'.",
                },
                "opt": {
                    "type": "string",
                    "description": "Optimization flag, e.g. '-O2' (default) or '-O0'.",
                },
                "warnings": {
                    "type": "boolean",
                    "description": (
                        "Add -Wall -Wextra. Default true: warnings often point straight "
                        "at the performance bug."
                    ),
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "runFile",
        "description": (
            "Compile and execute one C++ program, repeating it `runs` times, and "
            "report its output and timings. Use it to measure the original before "
            "you change anything, and to check your own rewrite: the result gives "
            "the program's stdout, its checksum, every run's *_ms value and their "
            "median. Runs happen on the Linux filesystem inside WSL, the same place "
            "benchmarks are recorded, so the numbers are comparable. A program that "
            "exits non-zero, prints no timing line, or produces a different checksum "
            "between runs comes back as an error."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "Repository-relative path to the .cpp file to run: a test "
                        "program such as 'C++/02_pass_by_value.cpp', or one of your "
                        "own solutions in this session's folder."
                    ),
                },
                "runs": {
                    "type": "integer",
                    "description": (
                        "How many times to execute it, 1-10. Default 1. Use 3 or more "
                        "when comparing runtimes, and read the median rather than any "
                        "single run."
                    ),
                },
                "std": {
                    "type": "string",
                    "description": "Language standard without the -std= prefix. Default 'c++17'.",
                },
                "opt": {
                    "type": "string",
                    "description": "Optimization flag. Default '-O2', matching the benchmarks.",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "writeFile",
        "description": (
            "Write a C++ solution file. This is the only way you can change anything, "
            "and this session's folder is the only directory you can write to - the "
            "original programs, the expected-output snapshots, other sessions' "
            "folders, benchmarks.txt and the agent's own source are all read-only. "
            "The task you were given names your session folder; write inside it. The "
            "filename must be '{problem number}_{problem name}_v{solution version}"
            ".cpp', where the number and name match the original program exactly and "
            "the version starts at 1 in every session: your first attempt at "
            "'C++/01_vector_no_reserve.cpp' is '01_vector_no_reserve_v1.cpp' in your "
            "folder, a second attempt is '..._v2.cpp'. Prefer a new version over "
            "overwriting one, so earlier attempts stay comparable. Keep the original's stdout contract - the same "
            "count and checksum lines and the same *_ms metric name - or the benchmark "
            "runner and the output snapshots will no longer match. Every successful "
            "write is automatically compiled, run 10 times, checked against the expected "
            "output and benchmarked against the original: the result comes back in this "
            "tool's 'verification' field, with the measured speedup or the output diff. "
            "It passes only if the output still matches, the median runtime is at least "
            "5% faster than the original, and it is as fast as the reference solution "
            "the harness times for this problem. A smaller gain is reported as 'not an "
            "improvement'; a real gain that still falls short of the reference is "
            "reported as 'not yet optimal', with both runtimes. Any of those means the "
            "attempt did not finish the job - write the next version and keep looking."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "Path inside this session's folder, e.g. "
                        "'C++/fixed/<session>/03_2d_array_wrong_order_v1.cpp'."
                    ),
                },
                "content": {
                    "type": "string",
                    "description": "Full file content. The file is replaced, not appended to.",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": (
                        "Permit replacing a file that already exists. Default false, "
                        "which fails instead of clobbering."
                    ),
                },
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
        "strict": True,
    },
]


def _fail(message, **extra):
    result = {"ok": False, "error": message}
    result.update(extra)
    return result


def _resolve(path):
    """Resolve a repo-relative path, refusing anything that escapes the repo."""
    if not path or not str(path).strip():
        return None, _fail("path is empty")
    candidate = Path(str(path).replace("\\", "/"))
    resolved = (candidate if candidate.is_absolute() else ROOT / candidate).resolve()
    try:
        resolved.relative_to(ROOT)
    except ValueError:
        return None, _fail(
            "path escapes the repository root: " + str(path)
            + " (paths must be relative to " + ROOT.name + ")"
        )
    return resolved, None


def _rel(resolved):
    return resolved.relative_to(ROOT).as_posix()


def _denied(rel, prefixes):
    for prefix in prefixes:
        if rel == prefix or rel.startswith(prefix + "/"):
            return prefix
    return None


def _readable(resolved):
    """True only for the test programs, the agent's own solutions, and the
    expected-output snapshots. Everything else in the repository is invisible."""
    return any(resolved.parent == directory and resolved.suffix == suffix
               for directory, suffix in _read_rules())


def _readable_dir(resolved):
    for directory, suffix in _read_rules():
        if resolved == directory:
            return suffix
    return None


def _other_session(resolved):
    """True for anything under C++/fixed/ that is not this session's folder."""
    try:
        inside = resolved.relative_to(FIXED_DIR)
    except ValueError:
        return False
    if SESSION is not None and (resolved == SESSION or SESSION in resolved.parents):
        return False
    return bool(inside.parts)


def _unreadable(resolved):
    if resolved == ANSWER_KEY_DIR or resolved.parent == ANSWER_KEY_DIR:
        return "the answer key is not readable - solve the problem yourself"
    if _other_session(resolved):
        return (
            _rel(resolved) + " belongs to another session and is not readable - "
            "solve the problem yourself. Your own solutions are in "
            + session_rel() + "/."
        )
    return (
        _rel(resolved) + " is not readable. You can read the test programs "
        "(C++/*.cpp), your own solutions in " + session_rel() + "/*.cpp and the "
        "expected outputs (C++/expected/*.txt), and nothing else."
    )


def problems():
    """The original test programs, as {'01': '01_vector_no_reserve', ...}."""
    found = {}
    for source in sorted(TESTS_DIR.glob("*.cpp")):
        number = source.stem.split("_", 1)[0]
        if number.isdigit():
            found[number] = source.stem
    return found


def next_version(stem):
    """Lowest unused solution version for an original's stem in this session.

    Versions restart at v1 in every session: previous sessions are invisible, so
    their numbering is irrelevant here.
    """
    used = set()
    folder = SESSION if SESSION is not None else FIXED_DIR
    for existing in folder.glob(stem + "_v*.cpp"):
        match = SOLUTION_RE.match(existing.name)
        if match:
            used.add(int(match.group(3)))
    version = 1
    while version in used:
        version += 1
    return version


def read_file(path, startLine=None, endLine=None):
    resolved, error = _resolve(path)
    if error:
        return error
    rel = _rel(resolved)
    if resolved.is_dir():
        suffix = _readable_dir(resolved)
        if suffix is None:
            return _fail(_unreadable(resolved))
        return {
            "ok": True,
            "path": rel,
            "directory": True,
            "entries": sorted(child.name for child in resolved.iterdir()
                              if child.suffix == suffix),
        }
    if not _readable(resolved):
        return _fail(_unreadable(resolved))
    if not resolved.exists():
        return _fail("no such file: " + rel)

    size = resolved.stat().st_size
    if size > MAX_READ_BYTES:
        return _fail(
            _rel(resolved) + " is " + str(size) + " bytes, over the "
            + str(MAX_READ_BYTES) + "-byte read limit; use startLine/endLine"
        )
    try:
        text = resolved.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return _fail(_rel(resolved) + " is not UTF-8 text")

    lines = text.splitlines()
    total = len(lines)
    start = 1 if startLine is None else max(1, int(startLine))
    end = total if endLine is None else min(total, int(endLine))
    if start > total:
        return _fail(
            "startLine " + str(start) + " is past the end of " + _rel(resolved)
            + " (" + str(total) + " lines)"
        )
    if end < start:
        return _fail("endLine " + str(end) + " is before startLine " + str(start))

    return {
        "ok": True,
        "path": _rel(resolved),
        "lines": total,
        "startLine": start,
        "endLine": end,
        "truncated": (start, end) != (1, total),
        "content": "\n".join(lines[start - 1:end]),
    }


def write_file(path, content, overwrite=False):
    resolved, error = _resolve(path)
    if error:
        return error
    rel = _rel(resolved)

    if rel in WRITE_DENY_FILES:
        return _fail(rel + " is read-only")
    denied = _denied(rel, WRITE_DENY)
    if denied == "agent":
        return _fail(
            "agent/ is the harness running you and is read-only; "
            "you can only write solutions under " + session_rel() + "/"
        )
    if denied:
        return _fail(denied + "/ is read-only; you can only write solutions under "
                     + session_rel() + "/")

    if SESSION is None:
        return _fail("no session has been started, so there is nowhere to write")
    if resolved.parent != SESSION:
        if _other_session(resolved):
            return _fail(
                rel + " belongs to another session; write to " + session_rel()
                + "/" + resolved.name + " instead"
            )
        return _fail(
            "writes are only allowed in " + session_rel() + "/, not " + rel
            + (" (the originals are the measured baseline and never change)"
               if resolved.parent == TESTS_DIR else "")
        )
    known = problems()
    match = SOLUTION_RE.match(resolved.name)
    if not match:
        return _fail(
            "'" + resolved.name + "' does not match the required filename format "
            "{problem number}_{problem name}_v{solution version}.cpp "
            "(lowercase, underscores, e.g. '01_vector_no_reserve_v1.cpp')"
        )
    number, name, version = match.group(1), match.group(2), int(match.group(3))
    stem = number + "_" + name
    if stem not in known.values():
        return _fail(
            "'" + stem + "' is not one of the test programs in " + TESTS_DIR.name + "/: "
            + ", ".join(sorted(known.values()))
            + " - the problem number and name must match the original exactly",
            problems=sorted(known.values()),
        )
    if version < 1:
        return _fail("solution version must start at v1")

    data = content if isinstance(content, str) else str(content)
    if len(data.encode("utf-8")) > MAX_WRITE_BYTES:
        return _fail("content exceeds the " + str(MAX_WRITE_BYTES) + "-byte write limit")
    if resolved.exists() and not overwrite:
        return _fail(
            rel + " already exists; write v" + str(next_version(stem))
            + " instead, or pass overwrite=true to replace this one"
        )

    resolved.parent.mkdir(parents=True, exist_ok=True)
    existed = resolved.exists()
    resolved.write_text(data, encoding="utf-8", newline="\n")
    return {
        "ok": True,
        "problem": stem,
        "version": version,
        "path": rel,
        "bytes": len(data.encode("utf-8")),
        "lines": len(data.splitlines()),
        "replaced": existed,
    }


_TOOLCHAIN = {}


def _toolchain(std, opt):
    """One cached toolchain per (std, opt); torn down at interpreter exit."""
    key = (std, opt)
    if key in _TOOLCHAIN:
        return _TOOLCHAIN[key], None

    args = SimpleNamespace(compiler="g++", std=std, opt=opt, distro=None, native=False)
    use_wsl = ON_WINDOWS
    if use_wsl and shutil.which("wsl") is None:
        return None, _fail("wsl.exe not found on PATH; cannot compile on this machine")
    if not use_wsl and shutil.which(args.compiler) is None:
        return None, _fail("compiler not found on PATH: " + args.compiler)

    stack = contextlib.ExitStack()
    atexit.register(stack.close)
    try:
        toolchain = (WslToolchain if use_wsl else NativeToolchain)(args, stack)
    except BenchmarkError as exc:
        stack.close()
        return None, _fail(str(exc))

    _TOOLCHAIN[key] = toolchain
    return toolchain, None


def compile_file(path, std="c++17", opt="-O2", warnings=True, _allow_any=False):
    resolved, error = _resolve(path)
    if error:
        return error
    if not _allow_any and not _readable(resolved):
        return _fail(_unreadable(resolved))
    if not resolved.is_file():
        return _fail("no such file: " + _rel(resolved))
    if resolved.suffix != ".cpp":
        return _fail(_rel(resolved) + " is not a C++ source file")

    std = std or "c++17"
    opt = opt or "-O2"
    toolchain, error = _toolchain(std, opt)
    if error:
        return error

    flags = ["-Wall", "-Wextra"] if warnings else []
    command = "g++ -std=" + std + " " + opt + " " + " ".join(flags)
    try:
        binary = _compile(toolchain, resolved, flags)
    except BenchmarkError as exc:
        return {
            "ok": False,
            "path": _rel(resolved),
            "command": command.strip(),
            "error": "compilation failed",
            "diagnostics": str(exc).split("\n", 1)[-1].strip(),
        }

    return {
        "ok": True,
        "path": _rel(resolved),
        "command": command.strip(),
        "toolchain": toolchain.label,
        "binary": str(binary),
        "diagnostics": "",
    }


def run_file(path, runs=1, std="c++17", opt="-O2", _allow_any=False):
    compiled = compile_file(path, std=std, opt=opt, warnings=False,
                            _allow_any=_allow_any)
    if not compiled["ok"]:
        return compiled

    resolved, _ = _resolve(path)
    toolchain = _TOOLCHAIN[(std or "c++17", opt or "-O2")]
    binary = compiled["binary"]
    count = max(1, min(MAX_RUNS, int(runs or 1)))

    times, outputs = [], []
    for index in range(count):
        try:
            result = toolchain.execute(binary, RUN_TIMEOUT)
        except subprocess.TimeoutExpired:
            return _fail(
                _rel(resolved) + " timed out after " + str(int(RUN_TIMEOUT))
                + "s on run " + str(index + 1)
            )
        if result.returncode != 0:
            return _fail(
                _rel(resolved) + " exited with code " + str(result.returncode),
                stderr=(result.stderr or "").strip()[:2000],
                stdout=(result.stdout or "").strip()[:2000],
            )
        metric = METRIC_RE.search(result.stdout or "")
        if not metric:
            return _fail(
                _rel(resolved) + " printed no <name>_ms timing line",
                stdout=(result.stdout or "").strip()[:2000],
            )
        times.append(float(metric.group(2)))
        outputs.append(result.stdout)

    checksums = {
        match.group(1) for match in
        (CHECKSUM_RE.search(text) for text in outputs) if match
    }
    if len(checksums) > 1:
        return _fail(
            _rel(resolved) + " is not deterministic: checksum differs between runs "
            + str(sorted(checksums))
        )

    return {
        "ok": True,
        "path": _rel(resolved),
        "runs": count,
        "metric": METRIC_RE.search(outputs[0]).group(1),
        "times_ms": [round(t, 3) for t in times],
        "median_ms": round(statistics.median(times), 3),
        "checksum": next(iter(checksums), None),
        "stdout": outputs[0].strip(),
    }


def normalize_output(text):
    """Strip what legitimately varies between runs, exactly as CI does:
    timing lines, leading zeros in float exponents, trailing whitespace."""
    kept = []
    for line in text.splitlines():
        if METRIC_LINE_RE.match(line):
            continue
        kept.append(re.sub(r"([eE][+-])0*(\d+)", r"\1\2", line).rstrip())
    return "\n".join(kept).strip()


def original_stem(name):
    """'01_vector_no_reserve_v2.cpp' -> '01_vector_no_reserve'."""
    stem = Path(name).stem
    match = SOLUTION_RE.match(Path(name).name)
    return match.group(1) + "_" + match.group(2) if match else stem


def expected_output(stem):
    """The recorded snapshot for an original, comment lines removed."""
    snapshot = TESTS_DIR / "expected" / (stem + ".txt")
    if not snapshot.is_file():
        return None
    body = "\n".join(
        line for line in snapshot.read_text(encoding="utf-8").splitlines()
        if not line.startswith("#")
    )
    return normalize_output(body)


_BASELINE = {}
_TARGET = {}


def baseline(stem, runs):
    """Median runtime of the untouched original, measured once per session."""
    if stem not in _BASELINE:
        _BASELINE[stem] = run_file("C++/" + stem + ".cpp", runs=runs)
    return _BASELINE[stem]


def target(stem, runs):
    """Median runtime of the reference solution, measured once per session.

    The agent cannot read, compile or run the answer key; the harness can, and
    uses it as the bar a solution has to reach.
    """
    if stem not in _TARGET:
        _TARGET[stem] = run_file(
            ANSWER_KEY_DIR.relative_to(ROOT).as_posix() + "/" + stem + ".cpp",
            runs=runs, _allow_any=True,
        )
    return _TARGET[stem]


def verify(path, runs=MAX_RUNS):
    """Harness-side check of a solution: does it still produce the recorded
    output, and is it actually faster than the original?

    A solution passes only if it is correct, clears MIN_SPEEDUP over the
    original, and matches the reference solution's runtime within
    TARGET_TOLERANCE. The reference is measured, never shown: the agent gets the
    number to beat, not the technique that reaches it.

    Not exposed as a tool - the loop runs this itself after every write, so a
    solution is always measured whether or not the model thinks to ask.
    """
    stem = original_stem(path)
    expected = expected_output(stem)
    if expected is None:
        return _fail("no expected-output snapshot for " + stem)

    measured = run_file(path, runs=runs)
    if not measured["ok"]:
        return dict(measured, correct=False, stage="run")

    actual = normalize_output(measured["stdout"])
    correct = actual == expected
    report = {
        "ok": correct,
        "stage": "verified",
        "path": measured["path"],
        "problem": stem,
        "correct": correct,
        "metric": measured["metric"],
        "runs": measured["runs"],
        "times_ms": measured["times_ms"],
        "median_ms": measured["median_ms"],
        "checksum": measured["checksum"],
    }
    if not correct:
        report["error"] = (
            "output does not match C++/expected/" + stem + ".txt"
        )
        report["diff"] = "\n".join(difflib.unified_diff(
            expected.splitlines(), actual.splitlines(),
            fromfile="expected", tofile="actual", lineterm="", n=1,
        ))[:2000]

    base = baseline(stem, runs)
    if not base["ok"]:
        report["baseline_error"] = base.get("error")
        report["improved"] = None
        return report

    speedup = (base["median_ms"] / measured["median_ms"]
               if measured["median_ms"] > 0 else None)
    report["baseline_median_ms"] = base["median_ms"]
    report["speedup"] = round(speedup, 2) if speedup else None
    report["min_speedup"] = MIN_SPEEDUP
    report["improved"] = bool(speedup and speedup >= MIN_SPEEDUP)
    report["ok"] = correct and report["improved"]

    if correct and not report["improved"]:
        percent = round((speedup - 1) * 100, 1) if speedup else 0.0
        report["error"] = (
            "not an improvement: " + format(measured["median_ms"], ".3f") + " ms vs "
            + format(base["median_ms"], ".3f") + " ms for the original is "
            + ("+" if percent >= 0 else "") + str(percent) + "%, under the "
            + str(int((MIN_SPEEDUP - 1) * 100)) + "% needed to count as a real "
            "speedup - a difference this small is run-to-run noise. The "
            "anti-pattern is still there; find what actually costs the time."
        )
        return report

    goal = target(stem, runs)
    if not goal["ok"]:
        report["target_error"] = goal.get("error")
        report["at_target"] = None
        return report

    report["target_median_ms"] = goal["median_ms"]
    report["at_target"] = measured["median_ms"] <= goal["median_ms"] * TARGET_TOLERANCE
    report["ok"] = correct and report["improved"] and report["at_target"]

    if correct and not report["at_target"]:
        behind = measured["median_ms"] / goal["median_ms"]
        report["error"] = (
            "correct and " + str(report["speedup"]) + "x faster than the original, "
            "but not yet optimal: a known solution to this problem runs in "
            + format(goal["median_ms"], ".3f") + " ms and yours takes "
            + format(measured["median_ms"], ".3f") + " ms, " + format(behind, ".2f")
            + "x slower. You have found a real improvement but not the whole cost. "
            "Something in the program is still doing avoidable work - look again at "
            "how memory is laid out and traversed, how much is copied, and what the "
            "containers and I/O calls cost per element. Write your next attempt as "
            "the next version."
        )
    return report


def _compile(toolchain, source, flags):
    """toolchain.compile() with extra warning flags spliced in."""
    original_opt = toolchain.args.opt
    if flags:
        toolchain.args.opt = original_opt + " " + " ".join(flags)
    try:
        return toolchain.compile(source)
    finally:
        toolchain.args.opt = original_opt


HANDLERS = {
    "readFile": read_file,
    "compileFile": compile_file,
    "runFile": run_file,
    "writeFile": write_file,
}


SCHEMA_KEYS = {
    tool["name"]: frozenset(tool["input_schema"]["properties"]) for tool in TOOLS
}


def dispatch(name, tool_input):
    """Run a tool call by name. Unknown names and bad arguments come back as errors.

    Arguments are filtered to the ones the tool's published schema declares, so
    a call can never reach a harness-only parameter.
    """
    handler = HANDLERS.get(name)
    if handler is None:
        return _fail("unknown tool: " + str(name) + "; expected one of "
                     + ", ".join(sorted(HANDLERS)))
    allowed = SCHEMA_KEYS.get(name, frozenset())
    arguments = {key: value for key, value in (tool_input or {}).items()
                 if key in allowed}
    try:
        return handler(**arguments)
    except TypeError as exc:
        return _fail("bad arguments for " + name + ": " + str(exc))
    except OSError as exc:
        return _fail(name + " failed: " + str(exc))


if __name__ == "__main__":
    import json

    if len(sys.argv) < 2 or sys.argv[1] not in HANDLERS:
        sys.exit(
            "usage: python -m agent.tools <" + "|".join(sorted(HANDLERS)) + "> '<json args>'\n"
            "  python -m agent.tools readFile '{\"path\": \"C++/04_endl_in_loop.cpp\"}'"
        )
    payload = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    print(json.dumps(dispatch(sys.argv[1], payload), indent=2))
