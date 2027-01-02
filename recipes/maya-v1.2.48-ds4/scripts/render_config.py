#!/usr/bin/env python3
"""Fill ds4_front.example.json from the environment and write valid JSON."""
import json
import os
import pathlib
import re
import sys

PLACEHOLDER = re.compile(r"\$\{([A-Z0-9_]+)(:int)?\}")
ALLOWED_EFFORT_WORDS = ("none", "low", "medium", "high")


def parse_reasoning_effort(raw: str):
    value = raw.strip()
    if value in ALLOWED_EFFORT_WORDS:
        return value
    if value.isascii() and value.isdecimal():
        number = int(value)
        if 1 <= number <= 100:
            return number
    raise ValueError(
        f"invalid REASONING_EFFORT={raw!r}: allowed values are "
        f"{', '.join(ALLOWED_EFFORT_WORDS)} or integer 1..100 (for token caps use THINKING_BUDGET)"
    )


def fill(value, env):
    if isinstance(value, dict):
        return {key: fill(item, env) for key, item in value.items()}
    if isinstance(value, list):
        return [fill(item, env) for item in value]
    if isinstance(value, str):
        def lookup(match):
            name = match.group(1)
            if name not in env:
                raise KeyError(name)
            return env[name]

        whole = PLACEHOLDER.fullmatch(value)
        if whole and whole.group(2):   # "${NAME:int}" becomes a JSON number
            return int(lookup(whole))
        return PLACEHOLDER.sub(lookup, value)
    return value


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: render_config.py TEMPLATE OUTPUT", file=sys.stderr)
        return 2
    template = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
    try:
        config = fill(template, os.environ)
        if config.get("thinking_budget", 0) < 0:
            raise ValueError(f"thinking_budget must be >= 0, got {config['thinking_budget']!r}")
        effort = os.environ.get("MAYA_REASONING_EFFORT", "")
        if effort:
            config["reasoning_effort"] = parse_reasoning_effort(effort)
        else:
            config.pop("reasoning_effort", None)
    except KeyError as missing:
        print(f"ERROR: environment variable {missing.args[0]} is not set", file=sys.stderr)
        return 1
    except ValueError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    pathlib.Path(sys.argv[2]).write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
