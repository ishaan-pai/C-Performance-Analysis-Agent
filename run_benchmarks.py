#!/usr/bin/env python3
"""Compile each C++ test, run it N times, record median runtime in benchmarks.txt.

On Windows the work is done inside WSL (not MinGW): sources are read from /mnt/c,
but binaries are built into and run from the distro's own /tmp, so file-writing
benchmarks measure ext4 rather than the much slower /mnt/c bridge.
"""

import argparse
import contextlib
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent
TESTS_DIR = ROOT / "C++"
FIXED_DIR = TESTS_DIR / "fixed"
BENCHMARKS = ROOT / "benchmarks.txt"
SEPARATOR = "-" * 79

METRIC_RE = re.compile(r"^(\w*_ms)\s*:\s*([0-9.eE+-]+)\s*$", re.MULTILINE)
CHECKSUM_RE = re.compile(r"^checksum\s*:\s*(\S+)\s*$", re.MULTILINE)

ON_WINDOWS = platform.system() == "Windows"
DOCKER_DISTROS = {"docker-desktop", "docker-desktop-data"}
NO_DISTRO_HINT = (
    "WSL has no general-purpose Linux distro installed (only Docker Desktop's\n"
    "internal VM, which has no compiler). Install one, then re-run:\n"
    "    wsl --install -d Ubuntu"
)


class BenchmarkError(RuntimeError):
    pass


def _run(cmd, **kwargs):
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("text", True)
    kwargs.setdefault("encoding", "utf-8")
    kwargs.setdefault("errors", "replace")
    return subprocess.run(cmd, **kwargs)


class NativeToolchain:
    """Compile and run directly on this machine (Linux, macOS, or explicit --native)."""

    def __init__(self, args, stack):
        self.args = args
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="bench-")))
        self.bin_dir, self.work_dir = tmp / "bin", tmp / "work"
        self.bin_dir.mkdir()
        self.work_dir.mkdir()

    @property
    def label(self):
        out = _run([self.args.compiler, "--version"])
        version = out.stdout.splitlines()[0].strip() if out.returncode == 0 else self.args.compiler
        return version + " (native)"

    def compile(self, source):
        binary = self.bin_dir / (source.stem + (".exe" if ON_WINDOWS else ""))
        cmd = ([self.args.compiler, "-std=" + self.args.std] + self.args.opt.split()
               + ["-o", str(binary), str(source)])
        result = _run(cmd)
        if result.returncode != 0:
            raise BenchmarkError("compile failed:\n" + result.stderr.strip())
        return binary

    def execute(self, binary, timeout):
        return _run([str(binary)], cwd=self.work_dir, timeout=timeout)


class WslToolchain:
    """Compile and run inside a WSL distro, keeping binaries on the Linux filesystem."""

    def __init__(self, args, stack):
        self.args = args
        self.distro = resolve_distro(args.distro)
        self.prefix = ["wsl", "-d", self.distro, "-e"]
        self.base = PurePosixPath("/tmp/bench-" + str(os.getpid()))
        self.bin_dir, self.work_dir = self.base / "bin", self.base / "work"
        self._wsl(["mkdir", "-p", str(self.bin_dir), str(self.work_dir)], check=True)
        stack.callback(lambda: self._wsl(["rm", "-rf", str(self.base)]))
        if self._wsl(["sh", "-c", "command -v " + args.compiler]).returncode != 0:
            raise BenchmarkError(
                args.compiler + " not found in WSL distro '" + self.distro + "'.\n"
                "Install it with: wsl -d " + self.distro + " -e sudo apt update && "
                "wsl -d " + self.distro + " -e sudo apt install -y build-essential"
            )

    def _wsl(self, cmd, check=False, **kwargs):
        result = _run(self.prefix + cmd, **kwargs)
        if check and result.returncode != 0:
            raise BenchmarkError("wsl " + " ".join(cmd) + " failed:\n" + result.stderr.strip())
        return result

    def _to_wsl_path(self, path):
        return self._wsl(["wslpath", "-a", "-u", str(path)], check=True).stdout.strip()

    @property
    def label(self):
        out = self._wsl([self.args.compiler, "--version"])
        version = out.stdout.splitlines()[0].strip() if out.returncode == 0 else self.args.compiler
        kernel = self._wsl(["uname", "-r"]).stdout.strip()
        return version + " (WSL: " + self.distro + ", kernel " + kernel + ")"

    def compile(self, source):
        binary = self.bin_dir / source.stem
        cmd = ([self.args.compiler, "-std=" + self.args.std] + self.args.opt.split()
               + ["-o", str(binary), self._to_wsl_path(source)])
        result = self._wsl(cmd)
        if result.returncode != 0:
            raise BenchmarkError("compile failed:\n" + result.stderr.strip())
        return binary

    def execute(self, binary, timeout):
        script = "cd " + str(self.work_dir) + " && exec " + str(binary)
        return _run(self.prefix + ["sh", "-c", script], timeout=timeout)


def wsl_distros():
    result = subprocess.run(["wsl", "-l", "-q"], capture_output=True)
    if result.returncode != 0:
        raise BenchmarkError("could not list WSL distros; is WSL installed?")
    text = result.stdout.decode("utf-16-le", errors="ignore")
    return [line.strip() for line in text.splitlines() if line.strip()]


def resolve_distro(requested):
    distros = wsl_distros()
    if requested:
        if requested not in distros:
            raise BenchmarkError(
                "WSL distro '" + requested + "' not found. Available: "
                + (", ".join(distros) or "none")
            )
        return requested
    usable = [d for d in distros if d.lower() not in DOCKER_DISTROS]
    if not usable:
        raise BenchmarkError(NO_DISTRO_HINT)
    return usable[0]


SOLUTION_SUFFIX_RE = re.compile(r"_v\d+$")


def expected_checksum(stem):
    """The checksum recorded in C++/expected/ for a program, or None."""
    original = SOLUTION_SUFFIX_RE.sub("", stem)
    snapshot = TESTS_DIR / "expected" / (original + ".txt")
    if not snapshot.is_file():
        return None
    match = CHECKSUM_RE.search(snapshot.read_text(encoding="utf-8"))
    return match.group(1) if match else None


def discover(only="all"):
    """The originals in C++/ plus the agent's solutions in C++/fixed/.

    Solutions are named <original>_v<N>.cpp, so sorting groups each problem's
    versions directly after the original they are trying to beat.
    """
    found = []
    if only in ("all", "originals"):
        found += sorted(TESTS_DIR.glob("*.cpp"))
    if only in ("all", "fixed"):
        found += sorted(FIXED_DIR.glob("*.cpp"))
    return sorted(found, key=lambda path: path.stem)


def machine_info():
    cpu = platform.processor() or platform.machine()
    if ON_WINDOWS:
        out = _run(["powershell", "-NoProfile", "-Command",
                    "(Get-CimInstance Win32_Processor | Select-Object -First 1).Name"],
                   timeout=60)
        if out.returncode == 0 and out.stdout.strip():
            cpu = out.stdout.strip()
    return cpu + ", host " + platform.system() + " " + platform.release()


def run_once(toolchain, binary, timeout):
    result = toolchain.execute(binary, timeout)
    if result.returncode != 0:
        raise BenchmarkError(
            "exited with code " + str(result.returncode) + "\n" + (result.stderr or "").strip()
        )
    metric = METRIC_RE.search(result.stdout)
    if not metric:
        raise BenchmarkError("no *_ms line in output:\n" + result.stdout.strip())
    checksum = CHECKSUM_RE.search(result.stdout)
    return metric.group(1), float(metric.group(2)), checksum.group(1) if checksum else None


def benchmark(source, toolchain, args):
    binary = toolchain.compile(source)
    label, times, checksums = None, [], set()
    for i in range(args.runs):
        name, ms, checksum = run_once(toolchain, binary, args.timeout)
        label = label or name
        times.append(ms)
        if checksum is not None:
            checksums.add(checksum)
        print("  run " + str(i + 1) + "/" + str(args.runs) + ": " + format(ms, ".3f") + " ms",
              flush=True)
    if len(checksums) > 1:
        raise BenchmarkError("checksum differs between runs: " + str(sorted(checksums)))
    return {
        "name": source.stem,
        "metric": label,
        "times": times,
        "median": statistics.median(times),
        "checksum": next(iter(checksums), None),
    }


def format_entry(results, failures, args, toolchain_label):
    lines = [
        "",
        date.today().isoformat() + "  " + args.tag + '  "' + TESTS_DIR.name + '" suite',
        "  config:   " + toolchain_label + ", -std=" + args.std + " " + args.opt,
        "            " + machine_info(),
        "  method:   " + str(args.runs) + " runs per program, median reported; timing from",
        "            std::chrono steady_clock around the hot section only",
        "",
    ]
    width = max((len(r["name"]) for r in results), default=0)
    for r in results:
        runs = "  ".join(format(t, ".3f") for t in r["times"])
        lines.append("  " + r["name"].ljust(width) + "  [" + r["metric"] + "]")
        lines.append("    runs (ms):  " + runs)
        median = "    median:     " + format(r["median"], ".3f") + " ms"
        if r["checksum"] is not None:
            median += "          checksum " + r["checksum"]
        lines.append(median)
        recorded = expected_checksum(r["name"])
        if recorded is not None and r["checksum"] not in (None, recorded):
            lines.append("    WRONG:      checksum " + r["checksum"] + " != "
                         + recorded + " recorded in C++/expected/"
                         + SOLUTION_SUFFIX_RE.sub("", r["name"]) + ".txt")
        lines.append("")
    for name, reason in failures:
        lines.append("  " + name + ": FAILED - " + reason.splitlines()[0])
    if failures:
        lines.append("")
    lines.append(SEPARATOR)
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("sources", nargs="*", type=Path,
                        help="specific .cpp files (default: the originals plus C++/fixed/)")
    parser.add_argument("--only", choices=["all", "originals", "fixed"], default="all",
                        help="which programs to measure (default: %(default)s)")
    parser.add_argument("--runs", type=int, default=10, help="runs per program (default: 10)")
    parser.add_argument("--compiler", default="g++")
    parser.add_argument("--std", default="c++17")
    parser.add_argument("--opt", default="-O2")
    parser.add_argument("--tag", default="baseline", help="label written with the entry")
    parser.add_argument("--timeout", type=float, default=600.0, help="per-run timeout in seconds")
    parser.add_argument("--distro", help="WSL distro to build in (default: first non-Docker one)")
    parser.add_argument("--native", action="store_true",
                        help="use the host compiler instead of WSL (not recommended on Windows)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the entry instead of appending it")
    args = parser.parse_args()

    if args.runs < 1:
        parser.error("--runs must be at least 1")

    use_wsl = ON_WINDOWS and not args.native
    if use_wsl and shutil.which("wsl") is None:
        sys.exit("wsl.exe not found on PATH.\n" + NO_DISTRO_HINT)
    if not use_wsl and shutil.which(args.compiler) is None:
        sys.exit("compiler not found on PATH: " + args.compiler)

    sources = [Path(s) for s in args.sources] or discover(args.only)
    if not sources:
        sys.exit("no .cpp files found in " + str(TESTS_DIR)
                 + (" or " + str(FIXED_DIR) if args.only != "originals" else ""))

    results, failures = [], []
    with contextlib.ExitStack() as stack:
        try:
            toolchain = (WslToolchain if use_wsl else NativeToolchain)(args, stack)
            label = toolchain.label
        except BenchmarkError as exc:
            sys.exit(str(exc))

        print(label)
        print("-std=" + args.std + " " + args.opt + ", " + str(args.runs) + " runs per program\n")
        for source in sources:
            print(source.name, flush=True)
            try:
                results.append(benchmark(source, toolchain, args))
            except (BenchmarkError, subprocess.TimeoutExpired) as exc:
                reason = "timed out" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
                print("  FAILED: " + reason.splitlines()[0], file=sys.stderr, flush=True)
                failures.append((source.stem, reason))

    if not results and not failures:
        sys.exit("nothing to record")

    entry = format_entry(results, failures, args, label)
    if args.dry_run:
        print(entry)
    else:
        if not BENCHMARKS.exists():
            BENCHMARKS.write_text(
                "BENCHMARK RESULTS\n=================\nProject: " + ROOT.name
                + "\n\n" + SEPARATOR + "\n", encoding="utf-8"
            )
        with BENCHMARKS.open("a", encoding="utf-8") as fh:
            fh.write(entry)
        print("\nappended " + str(len(results)) + " result(s) to " + BENCHMARKS.name)

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
