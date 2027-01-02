#!/usr/bin/env python3
"""render_config.py BASE OUT: copy the run config that setup wrote and apply the profile values.

BASE is only read. OUT gets the context, knobs and model id (no thinking truncation: Strata and
PolyStrata keep free thinking); the default output length goes to OUT's shared-settings file, which
the server reads at start.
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


def pick(env, injected: str, own: str, default: str) -> str:
    """ST_* from profile.toml wins, then the STRATA_* of config.env, then the default."""
    return env.get(injected) or env.get(own) or default


def render(base: dict, env) -> dict:
    config = dict(base)
    args = [str(a) for a in base["args"]]
    # Mistral 5 Nano and Muse configs use --ctx, Qwen4 --max-context.
    set_flag(args, ("--ctx", "--max-context"), pick(env, "ST_CONTEXT", "STRATA_CONTEXT", "131072"), append=False)
    for flag, name in (("--kv", "STRATA_KV"), ("--vram-reserve-mib", "STRATA_VRAM_RESERVE_MIB"),
                       ("--threads", "STRATA_THREADS")):
        if env.get(name):
            set_flag(args, (flag,), env[name])
    config["args"] = args
    model_id = pick(env, "ST_MODEL_ID", "STRATA_MODEL_ID", "")
    if model_id:
        config["model_name"] = model_id
    # Non-Maya engines keep free thinking: never inject reasoning_budget_tokens.
    config.pop("reasoning_budget_tokens", None)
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
          [f"max_tokens:int={pick(os.environ, 'ST_MAX_OUTPUT', 'STRATA_MAX_OUTPUT', '16384')}"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
