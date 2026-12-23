#!/usr/bin/env python3
"""The agent loop: hand Claude one C++ program and let it work until it stops.

    python -m agent.loop 01            # one problem by number
    python -m agent.loop all           # every program in C++/, one session each
    python -m agent.loop 05 --max-turns 20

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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import tools  # noqa: E402

MODEL = "claude-sonnet-5"
MAX_TOKENS = 32000
EFFORT = "high"
MAX_TURNS = 30
VERIFY_RUNS = 10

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
4. writeFile your rewrite to C++/fixed/<number>_<name>_v1.cpp. Every successful \
write is automatically compiled, run, diffed against the expected output and \
benchmarked against the original over 10 runs - read the 'verification' field \
that comes back. An attempt passes only if the output still matches AND it is at \
least 5% faster than the original. Wrong output fails however fast it is, and a \
1-2% gain is run-to-run noise, not an optimization: if you get one, the \
anti-pattern is still in there and you have not found it yet. Keep going.
5. compileFile and runFile as much as you need in between. Warnings count.
6. If a later attempt is meaningfully different, write it as _v2, _v3 and so on \
rather than overwriting - earlier versions stay comparable.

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
    import anthropic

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
    """Drive one conversation to completion. Returns the final assistant text."""
    messages = [{"role": "user", "content": prompt}]
    use_fallbacks = True
    final_text = ""

    for turn in range(1, max_turns + 1):
        message, use_fallbacks = _request(api, messages, use_fallbacks)

        if message.stop_reason == "refusal":
            detail = getattr(message, "stop_details", None)
            return "[refused" + (": " + str(detail.category) if detail else "") + "]"

        for block in message.content:
            if block.type == "thinking" and verbose and block.thinking:
                print("  thinking: " + block.thinking.strip().splitlines()[0][:100],
                      flush=True)
            elif block.type == "text" and block.text.strip():
                final_text = block.text
                if verbose:
                    print(block.text.strip(), flush=True)

        messages.append({"role": "assistant", "content": message.content})

        if message.stop_reason != "tool_use":
            if message.stop_reason == "max_tokens" and verbose:
                print("  [hit max_tokens]", flush=True)
            return final_text

        results = []
        for block in message.content:
            if block.type != "tool_use":
                continue
            result = tools.dispatch(block.name, block.input)
            if verbose:
                print("  " + block.name + "(" + _args(block.input) + ") -> "
                      + ("ok" if result.get("ok") else "ERROR: "
                         + str(result.get("error"))[:120]), flush=True)

            ok = result.get("ok", False)
            if block.name == "writeFile" and ok:
                checked = tools.verify(result["path"], runs=verify_runs)
                result["verification"] = checked
                ok = checked.get("ok", False)
                if verbose:
                    print("    verify: " + _verdict(checked), flush=True)

            results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": json.dumps(result),
                "is_error": not ok,
            })
        messages.append({"role": "user", "content": results})

    if verbose:
        print("  [stopped: hit the " + str(max_turns) + "-turn limit]", flush=True)
    return final_text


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
    if checked.get("improved") is False:
        line = "NOT AN IMPROVEMENT - " + line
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


def main():
    global MODEL, EFFORT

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
    parser.add_argument("--quiet", action="store_true", help="only print the final report")
    args = parser.parse_args()
    MODEL, EFFORT = args.model, args.effort

    targets = select(args.problem)
    api = client()
    print(MODEL + ", effort " + EFFORT + ", " + str(len(targets)) + " program(s)\n")

    for stem in targets:
        print("=" * 79)
        print(stem)
        print("=" * 79, flush=True)
        prompt = (
            "Optimize C++/" + stem + ".cpp. Its expected output is in "
            "C++/expected/" + stem + ".txt. Write your solution to C++/fixed/"
            + stem + "_v" + str(tools.next_version(stem)) + ".cpp."
        )
        run(api, prompt, max_turns=args.max_turns,
            verify_runs=args.verify_runs, verbose=not args.quiet)
        print(flush=True)

    return 0


if __name__ == "__main__":
    sys.exit(main())
