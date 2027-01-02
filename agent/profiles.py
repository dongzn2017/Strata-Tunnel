#!/usr/bin/env python3
"""profile.toml: validate, write, inject into a launch step, and compare a running endpoint.

  profiles.py check  profile.toml
  profiles.py env    profile.toml [--profile NAME] --step N    # export lines for setup/build scripts
  profiles.py exec   profile.toml [--profile NAME] --step N    # run that step in the foreground
  profiles.py verify profile.toml [--profile NAME]             # compare /v1/models with the profile
"""
import argparse
import json
import os
import pathlib
import re
import shlex
import sys
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
PLACEHOLDER = re.compile(r"<[A-Z][A-Z0-9_]*>")
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Derived from the endpoint and the step, so a step's env table may not set them.
INJECTED = ("ST_MODEL_ID", "ST_CONTEXT", "ST_MAX_OUTPUT", "ST_THINKING_BUDGET", "ST_REASONING_EFFORT",
            "ST_VISION", "ST_PORT")
REASONING_EFFORT_WORDS = ("none", "low", "medium", "high")
ROLES = {"single-model": ["primary"], "dual-agent": ["primary", "subagent"]}
KEY_VARS = ("ST_API_KEY", "MAYA_API_KEY", "STRATA_API_KEY", "LLAMA_API_KEY")


def floor() -> dict:
    return json.loads((ROOT / "catalog" / "catalog.json").read_text(encoding="utf-8"))["floor"]


def load(path) -> dict:
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError:
            sys.exit("Python 3.10 needs tomli: sudo apt install python3-tomli (or pip install tomli)")
    with open(path, "rb") as handle:
        return tomllib.load(handle)


def port_of(url: str):
    try:
        parts = urllib.parse.urlsplit(url)
        return parts.port if parts.scheme in ("http", "https") else None
    except ValueError:
        return None


def validate(data: dict, allow_placeholders: bool = False) -> list[str]:
    profiles = data.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        return ["no [profiles.*] table"]
    limits = floor()
    errors: list[str] = []
    for name, profile in profiles.items():
        def bad(message, name=name):
            errors.append(f"{name}: {message}")

        mode = profile.get("mode")
        if mode not in ROLES:
            bad("mode must be single-model or dual-agent")
            continue
        endpoints = profile.get("endpoints") or []
        steps = profile.get("steps") or []
        if sorted(str(e.get("role")) for e in endpoints) != sorted(ROLES[mode]):
            bad(f"{mode} needs exactly one endpoint per role: {', '.join(ROLES[mode])}")
        ports = {}
        for ep in endpoints:
            role = ep.get("role")
            ports[role] = port_of(str(ep.get("base_url", "")))
            if not ep.get("model_id"):
                bad(f"{role}: model_id is empty")
            if not ports[role]:
                bad(f"{role}: base_url needs http(s)://host:port")
            if not allow_placeholders and PLACEHOLDER.search(str(ep.get("base_url", ""))):
                bad(f"{role}: fill in the <...> placeholder in base_url")
            if not isinstance(ep.get("vision"), bool):
                bad(f"{role}: vision must be true or false")
            wrong = [key for key in ("context", "output") if type(ep.get(key)) is not int or ep[key] < limits[key]]
            for key in wrong:
                bad(f"{role}: {key} must be an integer >= {limits[key]}")
            if not wrong and not ep["output"] < ep["context"]:
                bad(f"{role}: needs output < context")
            if "thinking_budget" in ep:
                tb = ep["thinking_budget"]
                if type(tb) is not int or tb < 0:
                    bad(f"{role}: thinking_budget must be an integer >= 0 (0 or omitted = unlimited)")
                elif not wrong and tb > ep["output"]:
                    bad(f"{role}: needs thinking_budget <= output")
            if "reasoning_effort" in ep:
                re_val = ep["reasoning_effort"]
                valid_str = isinstance(re_val, str) and re_val in REASONING_EFFORT_WORDS
                valid_int = type(re_val) is int and 1 <= re_val <= 100
                if not (valid_str or valid_int):
                    bad(f"{role}: reasoning_effort must be one of {', '.join(REASONING_EFFORT_WORDS)} or an integer 1..100")
        if mode == "dual-agent" and len(set(ports.values())) != 2:
            bad("dual-agent endpoints need two different ports")
        if not steps:
            bad("no steps")
        for number, step in enumerate(steps):
            for key in ("host", "session", "cmd"):
                if not isinstance(step.get(key), str) or not step[key]:
                    bad(f"step {number}: {key} is empty")
            if type(step.get("wait_port")) is not int or not 0 < step["wait_port"] < 65536:
                bad(f"step {number}: wait_port must be a port number")
            if step.get("role") not in ports:
                bad(f"step {number}: role must name an endpoint")
            env = step.get("env", {})
            for key, value in env.items():
                if not ENV_NAME.match(key) or key in INJECTED:
                    bad(f"step {number}: env {key} is not allowed here")
                if not isinstance(value, str):
                    bad(f"step {number}: env {key} must be a string")
            if not allow_placeholders and PLACEHOLDER.search(" ".join([str(step.get("cmd")), *map(str, env.values())])):
                bad(f"step {number}: fill in the <...> placeholders")
        for role, port in ports.items():
            if port and not any(s.get("role") == role and s.get("wait_port") == port for s in steps):
                bad(f"{role}: no step of this role waits on port {port}")
    return errors


def step_env(profile: dict, number: int) -> dict:
    step = profile["steps"][number]
    ep = next(e for e in profile["endpoints"] if e["role"] == step["role"])
    env = {**step.get("env", {}), "ST_MODEL_ID": ep["model_id"], "ST_CONTEXT": str(ep["context"]),
           "ST_MAX_OUTPUT": str(ep["output"]), "ST_VISION": "on" if ep["vision"] else "off",
           "ST_PORT": str(step["wait_port"])}
    if "thinking_budget" in ep:
        env["ST_THINKING_BUDGET"] = str(ep["thinking_budget"])
    if "reasoning_effort" in ep:
        env["ST_REASONING_EFFORT"] = str(ep["reasoning_effort"])
    return env


def _key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key)


def _value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[%s]" % ", ".join(_value(item) for item in value)
    return json.dumps(str(value), ensure_ascii=False)


def dumps(data: dict) -> str:
    out: list[str] = []

    def table(header, items):
        out.extend(["", header, *(f"{_key(k)} = {_value(v)}" for k, v in items)])

    if data.get("settings"):
        table("[settings]", data["settings"].items())
    for name, profile in data["profiles"].items():
        base = f"profiles.{_key(name)}"
        table(f"[{base}]", [(k, v) for k, v in profile.items() if k not in ("steps", "endpoints", "tunnels")])
        for step in profile["steps"]:
            table(f"[[{base}.steps]]", [(k, v) for k, v in step.items() if k != "env"])
            if step.get("env"):
                table(f"[{base}.steps.env]", step["env"].items())
        for section in ("endpoints", "tunnels"):
            for item in profile.get(section, []):
                table(f"[[{base}.{section}]]", item.items())
    return "\n".join(out).lstrip("\n") + "\n"


def compare(endpoint: dict, entries: list[dict]) -> list[tuple[str, str, object]]:
    """(field, OK | Mismatch | Unverified, served value) for one endpoint."""
    entry = next((e for e in entries if e.get("id") == endpoint["model_id"]), None)
    if entry is None:
        return [("model_id", "Mismatch", [e.get("id") for e in entries])]
    n_ctx = (entry.get("meta") or {}).get("n_ctx") or entry.get("context_length")
    modalities = (entry.get("architecture") or {}).get("input_modalities") or entry.get("input_modalities")

    def status(served, expected):
        return "Unverified" if served is None else "OK" if served == expected else "Mismatch"

    return [("model_id", "OK", entry["id"]),
            ("context", status(n_ctx, endpoint["context"]), n_ctx),
            ("vision", status(None if modalities is None else "image" in modalities, endpoint["vision"]), modalities)]


def api_key(profile: dict, role: str) -> str:
    """A key from the shell, else from API_KEY_FILE (the shell's, or this endpoint's step)."""
    key = next((os.environ[v] for v in KEY_VARS if os.environ.get(v)), "")
    if not key:
        paths = [os.environ.get("API_KEY_FILE")]
        paths += [s.get("env", {}).get("API_KEY_FILE") for s in profile["steps"] if s["role"] == role]
        for path in filter(None, paths):
            if pathlib.Path(path).is_file():
                key = (pathlib.Path(path).read_text(encoding="utf-8").splitlines() or [""])[0]
                break
    return key.strip().split(",")[0]


def listed_models(base_url: str, key: str) -> list[dict]:
    request = urllib.request.Request(base_url.rstrip("/") + "/v1/models")
    if key:
        request.add_header("Authorization", "Bearer " + key)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=10) as response:
        return json.load(response)["data"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["check", "env", "exec", "verify"])
    parser.add_argument("path")
    parser.add_argument("--profile", default="", help="profile name; optional when the file has only one")
    parser.add_argument("--step", type=int, help="step index for env and exec, counted from 0")
    args = parser.parse_args()

    data = load(args.path)
    profiles = data.get("profiles") or {}
    name = args.profile or (next(iter(profiles)) if len(profiles) == 1 else "")
    if args.action == "check":
        chosen = {args.profile: profiles.get(args.profile, {})} if args.profile else profiles
    elif name not in profiles:
        sys.exit(f"choose --profile from: {', '.join(profiles) or 'none'}")
    else:
        chosen = {name: profiles[name]}
    errors = validate({"profiles": chosen})
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    if args.action == "check":
        print(f"OK: {len(chosen)} profile(s)")
        return 0
    profile = profiles[name]
    if args.action == "verify":
        failed = False
        for endpoint in profile["endpoints"]:
            try:
                rows = compare(endpoint, listed_models(endpoint["base_url"], api_key(profile, endpoint["role"])))
            except (OSError, ValueError, KeyError, TypeError) as error:
                print(f"{endpoint['role']}: NOT READY: {error}")
                failed = True
                continue
            for field, status, served in rows:
                print(f"{endpoint['role']}: {field} {status} (served: {served})")
                failed = failed or status == "Mismatch"
        return 1 if failed else 0

    if args.step is None or not 0 <= args.step < len(profile["steps"]):
        sys.exit(f"--step must be 0..{len(profile['steps']) - 1}")
    env = step_env(profile, args.step)
    if args.action == "env":
        print("".join(f"export {k}={shlex.quote(v)}\n" for k, v in env.items()), end="")
        return 0
    step = profile["steps"][args.step]
    print(f"[{name}] step {args.step} (host {step['host']}): {step['cmd']}", file=sys.stderr, flush=True)
    os.execvpe("bash", ["bash", "-c", step["cmd"]], {**os.environ, **env})


if __name__ == "__main__":
    sys.exit(main())
