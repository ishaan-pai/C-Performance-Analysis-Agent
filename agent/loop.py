#!/usr/bin/env python3
"""The agent loop: hand Claude one C++ program and let it work until it stops.

    python -m agent.loop 01            # one problem by number
    python -m agent.loop all           # every program in C++/, in order, one
                                       # session each, then a summary table
    python -m agent.loop 05 --max-turns 20

A sequential run keeps going if one problem's session fails, and reports which
problems reached the reference solution's runtime at the end. Ctrl+C stops the
batch after the problem in flight.

Claude gets four tools (agent/tools.py): readFile, compileFile, runFile, and
writeFile. writeFile only accepts C++/fixed/{number}_{name}_v{version}.cpp, so
the loop itself needs no permission logic - the tool layer is the sandbox.

After every successful write the harness verifies the solution itself - compile,
run, diff against the expected output, benchmark against the original - and hands
the result back to Claude in the tool result. A write whose output does not match
comes back as a tool error.

The API key is read from .env at the repository root (ANTHROPIC_API_KEY=...).
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import tools  # noqa: E402

MODEL = "claude-sonnet-5"
MAX_TOKENS = 32000
EFFORT = "high"
MAX_TURNS = 30
VERIFY_RUNS = 10

RUNS_DIR = Path(__file__).resolve().parent.parent / "runs"

FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = ("claude-opus-", "claude-fable-", "claude-mythos-")

SYSTEM = """You are a C++ performance engineer working inside a benchmark \
repository.

Each program in C++/ contains one deliberate performance anti-pattern. Your job, \
for the program you are given: find it, understand why it costs what it costs, \
and write a corrected version.

How to work:
1. readFile the program and read it properly before changing anything. The \
anti-pattern is a real algorithmic or memory-behaviour problem, not a style nit.
2. readFile C++/expected/<name>.txt to see the output your version must still \
produce.
3. runFile the original a few times so you know what you are starting from.
4. writeFile your rewrite to <your session folder>/<number>_<name>_v1.cpp. The \
task names your session folder; it is the only place you can write, and the only \
solutions you can read back are the ones you put there - earlier sessions' \
folders are blocked, so solve the problem yourself. Every successful write is \
automatically compiled, run, diffed against the expected output and benchmarked \
against the original over 10 runs - read the 'verification' field that comes back.
5. An attempt passes only if all three of these hold: the output still matches, \
it is at least 5% faster than the original, and it is as fast as the reference \
solution for the problem. A reference solution exists for every program and the \
harness times it. You cannot see it, but when you fall short the verification \
tells you its runtime next to yours. Wrong output fails however fast it is, and \
a 1-2% gain is run-to-run noise rather than an optimization.
6. Anything short of passing means keep working: write the next version and try \
a different idea. Do not stop at an attempt that is merely better than the \
original - stop when you match or beat the reference. If you are close but not \
there, the remaining cost is somewhere you have not looked yet.
7. compileFile and runFile as much as you need in between. Warnings count.
8. Write each attempt as _v2, _v3 and so on rather than overwriting - earlier \
versions stay comparable.

Hard requirements for the rewrite:
- Identical stdout, except the timing line. The same count lines and the same \
`checksum:` value as the original, byte for byte. A rewrite that changes the \
checksum is wrong, however fast it is.
- The same timing metric name (build_ms, call_ms, traverse_ms, write_ms, \
lookup_ms) on its own line, and std::chrono steady_clock brackets around the \
same logical work as the original. Do not shrink the measured region, do not \
move work out of it, and do not reduce the problem size - that is measurement \
fraud, not optimization.
- Keep the program self-contained and standard C++17. No new dependencies, no \
compiler-specific intrinsics, no threads.
- Open the file with a short comment naming the anti-pattern and the fix.

Timings vary from run to run, so compare medians over several runs and never \
draw a conclusion from a single run.

When you are done, report in a few sentences: the anti-pattern, the fix, why it \
is faster, and the file you wrote. Be concrete and brief."""


def load_dotenv(path=None):
    """Minimal KEY=VALUE reader for .env. Existing environment variables win."""
    env_path = Path(path) if path else tools.ROOT / ".env"
    if not env_path.is_file():
        return False
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value
    return True


def client():
    try:
        import anthropic
    except ImportError:
        venv = tools.ROOT / ".venv" / ("Scripts" if os.name == "nt" else "bin")
        runner = venv / ("python.exe" if os.name == "nt" else "python")
        sys.exit(
            "the anthropic SDK is not installed for this interpreter:\n"
            "    " + sys.executable + "\n\n"
            + ("Use the project's virtual environment instead:\n"
               "    " + str(runner) + " -m agent.loop ...\n"
               if runner.is_file() else
               "Create the virtual environment and install it:\n"
               "    python -m venv .venv\n"
               "    " + str(runner) + " -m pip install -r requirements.txt\n")
        )

    load_dotenv()
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit(
            "ANTHROPIC_API_KEY is not set.\n"
            "Put it in " + str(tools.ROOT / ".env") + " as:\n"
            "    ANTHROPIC_API_KEY=sk-ant-..."
        )
    return anthropic.Anthropic()


def _request(api, messages, use_fallbacks=True):
    """One streamed turn. Returns (message, use_fallbacks) - the flag goes False
    if this SDK or account cannot do server-side fallbacks, so later turns skip it."""
    import anthropic

    kwargs = {
        "model": MODEL,
        "max_tokens": MAX_TOKENS,
        "system": [{
            "type": "text",
            "text": SYSTEM,
            "cache_control": {"type": "ephemeral"},
        }],
        "messages": messages,
        "tools": tools.TOOLS,
        "thinking": {"type": "adaptive", "display": "summarized"},
        "output_config": {"effort": EFFORT},
    }

    if use_fallbacks and MODEL.startswith(FALLBACK_MODELS):
        try:
            with api.beta.messages.stream(
                betas=[FALLBACK_BETA], fallbacks="default", **kwargs
            ) as stream:
                return stream.get_final_message(), True
        except (TypeError, anthropic.BadRequestError) as exc:
            print("  [server-side fallbacks unavailable, continuing without: "
                  + str(exc).split("\n")[0][:120] + "]", flush=True)

    with api.messages.stream(**kwargs) as stream:
        return stream.get_final_message(), False


def run(api, prompt, max_turns=MAX_TURNS, verify_runs=VERIFY_RUNS, verbose=True):
    """Drive one conversation to completion.

    Returns the record of the session: the final message, every verification
    the harness ran, each tool call, token usage, and why the loop ended.
    """
    messages = [{"role": "user", "content": prompt}]
    use_fallbacks = True
    final_text = ""
    attempts, calls, usage = [], [], {}
    turn = 0

    for turn in range(1, max_turns + 1):
        message, use_fallbacks = _request(api, messages, use_fallbacks)
        _add_usage(usage, message)

        if message.stop_reason == "refusal":
            detail = getattr(message, "stop_details", None)
            return _session(
                "[refused" + (": " + str(detail.category) if detail else "") + "]",
                attempts, calls, usage, turn, "refusal")

        for block in message.content:
            if block.type == "thinking" and verbose and block.thinking:
                say("  thinking: " + block.thinking.strip().splitlines()[0][:100],
                    flush=True)
            elif block.type == "text" and block.text.strip():
                final_text = block.text
                if verbose:
                    say(block.text.strip(), flush=True)

        messages.append({"role": "assistant", "content": message.content})

        if message.stop_reason != "tool_use":
            if message.stop_reason == "max_tokens" and verbose:
                print("  [hit max_tokens]", flush=True)
            return _session(final_text, attempts, calls, usage, turn,
                            message.stop_reason)

        results = []
        for block in message.content:
            if block.type != "tool_use":
                continue
            result = tools.dispatch(block.name, block.input)
            if verbose:
                say("  " + block.name + "(" + _args(block.input) + ") -> "
                    + ("ok" if result.get("ok") else "ERROR: "
                       + str(result.get("error"))[:120]), flush=True)

            ok = result.get("ok", False)
            if block.name == "writeFile" and ok:
                checked = tools.verify(result["path"], runs=verify_runs)
                result["verification"] = checked
                attempts.append(checked)
                ok = checked.get("ok", False)
                if verbose:
                    print("    verify: " + _verdict(checked), flush=True)

            calls.append({
                "turn": turn,
                "tool": block.name,
                "input": {key: (str(len(str(value))) + " bytes" if key == "content"
                                else value)
                          for key, value in (block.input or {}).items()},
                "ok": ok,
                "error": None if ok else str(result.get("error"))[:300],
            })
            results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": json.dumps(result),
                "is_error": not ok,
            })
        messages.append({"role": "user", "content": results})

    if verbose:
        print("  [stopped: hit the " + str(max_turns) + "-turn limit]", flush=True)
    return _session(final_text, attempts, calls, usage, turn, "turn_limit")


def say(*parts, **kwargs):
    """print() that cannot kill a session: model text may hold characters the
    Windows console codepage has no mapping for."""
    try:
        print(*parts, **kwargs)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", "ascii") or "ascii"
        cleaned = [str(part).encode(encoding, "replace").decode(encoding)
                   for part in parts]
        print(*cleaned, **kwargs)


def _add_usage(usage, message):
    """Accumulate token counts across the turns of one session."""
    counts = getattr(message, "usage", None)
    if counts is None:
        return
    for field in ("input_tokens", "output_tokens",
                  "cache_creation_input_tokens", "cache_read_input_tokens"):
        value = getattr(counts, field, None)
        if value:
            usage[field] = usage.get(field, 0) + value


def _session(text, attempts, calls, usage, turns, stopped):
    return {
        "text": text,
        "attempts": attempts,
        "calls": calls,
        "usage": usage,
        "turns": turns,
        "stopped": stopped,
    }


def _record_path(folder, stem):
    """<session>/<problem>.json, numbered if that problem ran twice in one session."""
    path = folder / (stem + ".json")
    attempt = 2
    while path.exists():
        path = folder / (stem + "_" + str(attempt) + ".json")
        attempt += 1
    return path


def record_run(stem, prompt, outcome, settings, started, seconds):
    """Write this problem's record into its session's folder under runs/, and
    append a row to that session's index and to the overall one."""
    session = tools.session_name() or "unsessioned"
    folder = RUNS_DIR / session
    folder.mkdir(parents=True, exist_ok=True)
    best = _best(outcome["attempts"]) or _closest(outcome["attempts"])
    record = {
        "started": started.isoformat(timespec="seconds"),
        "seconds": round(seconds, 1),
        "problem": stem,
        "session": tools.session_name(),
        "session_folder": tools.session_rel(),
        "result": ("pass" if (best and best.get("ok")) else
                   "short" if best else "none"),
        "settings": settings,
        "prompt": prompt,
        "turns": outcome["turns"],
        "stopped": outcome["stopped"],
        "usage": outcome["usage"],
        "calls": outcome["calls"],
        "attempts": outcome["attempts"],
        "report": outcome["text"],
    }
    path = _record_path(folder, stem)
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")

    columns = [
        started.strftime("%Y-%m-%d %H:%M:%S"),
        stem.ljust(24),
        record["result"].upper().ljust(5),
        (str(outcome["turns"]) + " turns").rjust(8),
        (format(seconds, ".0f") + "s").rjust(6),
        ((format(best["median_ms"], ".1f") + " ms") if best else "-").rjust(10),
        ((str(best.get("speedup")) + "x") if best and best.get("speedup")
         else "-").rjust(7),
    ]
    _append_row(folder / "index.txt", "SESSION " + session,
                "  ".join(columns + [path.name]))
    _append_row(RUNS_DIR / "index.txt", "AGENT RUNS",
                "  ".join(columns[:1] + [session.ljust(19)] + columns[1:]
                          + [session + "/" + path.name]))
    return path


def _append_row(index, heading, row):
    if not index.exists():
        index.write_text(heading + "\n" + "=" * len(heading) + "\n\n",
                         encoding="utf-8")
    with index.open("a", encoding="utf-8") as fh:
        fh.write(row + "\n")


def _verdict(checked):
    """One line summarising a verification result."""
    if checked.get("stage") == "run":
        return "FAILED to run - " + str(checked.get("error"))[:120]
    if not checked.get("correct"):
        return "WRONG OUTPUT - " + str(checked.get("error"))[:120]
    line = ("correct, " + str(checked["median_ms"]) + " ms median ("
            + checked["metric"] + ")")
    if checked.get("speedup"):
        line += ", " + str(checked["speedup"]) + "x vs original ("
        line += str(checked["baseline_median_ms"]) + " ms)"
    if checked.get("target_median_ms"):
        line += ", target " + str(checked["target_median_ms"]) + " ms"
    if checked.get("improved") is False:
        line = "NOT AN IMPROVEMENT - " + line
    elif checked.get("at_target") is False:
        line = "NOT YET OPTIMAL - " + line
    return line


def _args(tool_input):
    """Compact one-line rendering of a tool call's arguments."""
    parts = []
    for key, value in (tool_input or {}).items():
        if key == "content":
            parts.append("content=" + str(len(str(value))) + "B")
        else:
            parts.append(key + "=" + json.dumps(value))
    return ", ".join(parts)


def select(selector):
    """'01' / 'vector' / a filename / 'all' -> the original stems to work on."""
    known = tools.problems()
    if selector in ("all", "*"):
        return [known[number] for number in sorted(known)]
    needle = selector.lower().removesuffix(".cpp")
    if needle in known:
        return [known[needle]]
    matches = [stem for stem in known.values() if needle in stem.lower()]
    if not matches:
        sys.exit(
            "no test program matches '" + selector + "'. Known programs:\n  "
            + "\n  ".join(known[number] for number in sorted(known))
        )
    return matches


def _best(attempts):
    """The passing attempt, if any: correct, improved, and at the reference."""
    passing = [a for a in attempts if a.get("ok")]
    return min(passing, key=lambda a: a["median_ms"]) if passing else None


def _closest(attempts):
    """The fastest correct attempt, passing or not."""
    correct = [a for a in attempts if a.get("correct") and a.get("median_ms")]
    return min(correct, key=lambda a: a["median_ms"]) if correct else None


def summarize(finished):
    """One line per problem after a sequential run."""
    print("=" * 79)
    print("SUMMARY")
    print("=" * 79)
    width = max((len(stem) for stem, _ in finished), default=0)
    for stem, outcome in finished:
        attempts = outcome["attempts"]
        best = _best(attempts) or _closest(attempts)
        row = "  " + stem.ljust(width) + "  "
        if best is None:
            row += "NO SOLUTION".ljust(12) + " (" + str(len(attempts)) + " attempt(s), "
            row += "stopped: " + str(outcome["stopped"]) + ")"
        else:
            row += ("PASS" if best.get("ok") else "SHORT").ljust(12)
            row += (format(best["median_ms"], ".1f") + " ms").rjust(11)
            if best.get("speedup"):
                row += "  " + (str(best["speedup"]) + "x").rjust(7)
            if best.get("target_median_ms"):
                row += "  target " + format(best["target_median_ms"], ".1f") + " ms"
            row += "  (" + str(len(attempts)) + " attempt(s))"
        print(row)
    passed = sum(1 for _, o in finished if _best(o["attempts"]))
    print("\n  " + str(passed) + " of " + str(len(finished)) + " at or past the reference")
    print("=" * 79, flush=True)


def main():
    global MODEL, EFFORT

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("problem", help="problem number, name fragment, or 'all'")
    parser.add_argument("--max-turns", type=int, default=MAX_TURNS,
                        help="tool-use rounds before giving up (default: %(default)s)")
    parser.add_argument("--model", default=MODEL, help="default: %(default)s")
    parser.add_argument("--effort", default=EFFORT,
                        choices=["low", "medium", "high", "xhigh", "max"])
    parser.add_argument("--verify-runs", type=int, default=VERIFY_RUNS,
                        help="runs per measurement in the post-write check (default: %(default)s)")
    parser.add_argument("--session", metavar="NAME",
                        help="write solutions to C++/fixed/NAME instead of a new "
                             "timestamped folder (reuses it if it already exists)")
    parser.add_argument("--quiet", action="store_true", help="only print the final report")
    args = parser.parse_args()
    MODEL, EFFORT = args.model, args.effort

    targets = select(args.problem)
    api = client()
    session = tools.start_session(args.session)
    print(MODEL + ", effort " + EFFORT + ", " + str(len(targets)) + " program(s)")
    print("session " + session.name + " -> " + tools.session_rel() + "/\n")
    settings = {
        "session": session.name,
        "model": MODEL,
        "effort": EFFORT,
        "max_tokens": MAX_TOKENS,
        "max_turns": args.max_turns,
        "verify_runs": args.verify_runs,
    }
    finished = []

    for stem in targets:
        print("=" * 79)
        print(stem)
        print("=" * 79, flush=True)
        prompt = (
            "Optimize C++/" + stem + ".cpp. Its expected output is in "
            "C++/expected/" + stem + ".txt. This session's folder is "
            + tools.session_rel() + "/ - it is the only place you can write, and "
            "the only solutions you can read are the ones you put there. Write your "
            "solution to " + tools.session_rel() + "/" + stem + "_v"
            + str(tools.next_version(stem)) + ".cpp."
        )
        started, clock = datetime.now(), time.monotonic()
        try:
            outcome = run(api, prompt, max_turns=args.max_turns,
                          verify_runs=args.verify_runs, verbose=not args.quiet)
        except KeyboardInterrupt:
            print("\ninterrupted - stopping before " + stem, flush=True)
            break
        except Exception as exc:
            detail = type(exc).__name__ + ": " + str(exc).split("\n")[0][:200]
            print("  SESSION FAILED: " + detail, file=sys.stderr, flush=True)
            outcome = _session("", [], [], {}, 0, detail)
        record = record_run(stem, prompt, outcome, settings, started,
                            time.monotonic() - clock)
        print("  recorded " + record.relative_to(tools.ROOT).as_posix(), flush=True)
        finished.append((stem, outcome))
        print(flush=True)

    if len(finished) > 1 or args.quiet:
        summarize(finished)
    return 0 if all(_best(o["attempts"]) for _, o in finished) else 1


if __name__ == "__main__":
    sys.exit(main())
