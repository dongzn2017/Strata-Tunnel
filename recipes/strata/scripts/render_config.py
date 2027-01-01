#!/usr/bin/env python3
"""render_config.py BASE OUT: copy the run config that setup wrote and apply the profile values.

BASE is only read. OUT gets the context, knobs, model id and thinking budget; the default output
length goes to OUT's shared-settings file, which the server reads at start.
"""
import json
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "_common"))
from merge_json import merge  # noqa: E402


def set_flag(args: list, names: tuple, value: str, append: bool = True) -> None:
    for name in names:
        if name in args:
            args[args.index(name) + 1] = value
            return
    if not append:
        raise SystemExit(f"the run config has none of {', '.join(names)}; run setup again")
    args += [names[-1], value]


def render(base: dict, env) -> dict:
    config = dict(base)
    args = [str(a) for a in base["args"]]
    # Mistral 5 Nano configs use --ctx, the others --max-context.
    set_flag(args, ("--ctx", "--max-context"), env.get("ST_CONTEXT", "131072"), append=False)
    for flag, name in (("--kv", "STRATA_KV"), ("--vram-reserve-mib", "STRATA_VRAM_RESERVE_MIB"),
                       ("--threads", "STRATA_THREADS")):
        if env.get(name):
            set_flag(args, (flag,), env[name])
    config["args"] = args
    if env.get("ST_MODEL_ID"):
        config["model_name"] = env["ST_MODEL_ID"]
    config["reasoning_budget_tokens"] = int(env.get("ST_THINKING_BUDGET", "4096"))
    return config


def main() -> int:
    if len(sys.argv) != 3:
        sys.exit("usage: render_config.py BASE OUT")
    base, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
    if base.resolve() == out.resolve():
        sys.exit("OUT must differ from BASE")
    config = render(json.loads(base.read_text(encoding="utf-8")), os.environ)
    out.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    merge(pathlib.Path(str(out.with_suffix("")) + ".shared-settings.json"),
          [f"max_tokens:int={os.environ.get('ST_MAX_OUTPUT', '16384')}"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
