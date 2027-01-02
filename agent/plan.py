#!/usr/bin/env python3
"""Pick engine, model and topology from probe JSON and write the first profile.toml.

  plan.py --probe .sidecar/front.json [--probe .sidecar/back.json] [--pick ID] [--lan] [--write-profile profile.toml]

Nothing is downloaded or started.
"""
import argparse
import json
import pathlib
import re
import sys

import profiles

ROOT = pathlib.Path(__file__).resolve().parent.parent
# The OS reports less RAM than the marketing size (about 62 GiB on a "64 GB" PC).
HEADROOM = 0.92
DUAL_AGENT_PRIORITY = 90
PORTS = {"primary": 8080, "subagent": 8081}


def load_catalog() -> dict:
    return json.loads((ROOT / "catalog" / "catalog.json").read_text(encoding="utf-8"))


def node_facts(probe: dict) -> dict:
    best = max(probe.get("gpus") or [], key=lambda g: g.get("vram_total_mib", 0), default={})
    return {
        "name": probe.get("name") or "local",
        "os": probe.get("os", ""),
        "vram_gb": round(best.get("vram_total_mib", 0) / 1024, 1),
        "compute_cap": str(best.get("compute_cap", "")),
        "driver": str(best.get("driver", "")),
        "glibc": str(probe.get("glibc", "")),
        "ram_gb": float(probe.get("ram_total_gb") or 0),
        "disk_free_gb": float(probe.get("disk_free_gb") or 0),
        "nics_mbps": probe.get("nics_mbps") or [],
        "tools": probe.get("tools") or {},
        "oomd_active": bool(probe.get("oomd_active")),
        "home": probe.get("home") or "<HOME>",
        "repo": probe.get("repo") or "<REPO>",
    }


def version(text: str) -> tuple:
    return tuple(int(part) for part in re.findall(r"\d+", str(text)))


def engine_blockers(engine: dict, node: dict) -> list[str]:
    who, req = node["name"], engine.get("requires", {})
    if node["os"] != "linux":
        return [f"{who}: recipes need Linux"]
    cap = node["compute_cap"]
    if not cap:
        return [f"{who}: no NVIDIA GPU found"]
    reasons = []
    if "compute_caps" in req and cap not in req["compute_caps"]:
        reasons.append(f"{who}: primary GPU must be compute capability {' or '.join(req['compute_caps'])}, is {cap}")
    if "compute_cap_min" in req and version(cap) < version(req["compute_cap_min"]):
        reasons.append(f"{who}: compute capability {cap} < {req['compute_cap_min']}")
    for key in ("driver", "glibc"):
        if key in req and node[key] and version(node[key]) < version(req[key]):
            reasons.append(f"{who}: {key} {node[key]} < {req[key]}")
    return reasons


def size_blockers(needs: dict, node: dict, prefix: str = "") -> list[str]:
    who, reasons = node["name"], []
    vram, ram = needs.get(prefix + "vram_gb", 0), needs.get(prefix + "ram_gb", 0)
    if node["vram_gb"] < vram:
        reasons.append(f"{who}: needs {vram} GB VRAM, has {node['vram_gb']}")
    if node["ram_gb"] < ram * HEADROOM:
        reasons.append(f"{who}: needs {ram} GB RAM, has {node['ram_gb']}")
    if not prefix and "max_ram_gb" in needs and node["ram_gb"] >= needs["max_ram_gb"] * HEADROOM:
        reasons.append(f"{who}: enough RAM for a larger variant")
    return reasons


def blockers(catalog: dict, choice: dict, head: dict, peer: dict | None = None) -> list[str]:
    engine = catalog["engines"][choice["engine"]]
    reasons = engine_blockers(engine, head) + size_blockers(choice["needs"], head)
    if peer:
        reasons += engine_blockers(engine, peer) + size_blockers(choice["needs"], peer, "peer_")
    return reasons


def service(catalog: dict, role: str, choice: dict, node_key: str, node: dict) -> dict:
    engine = catalog["engines"][choice["engine"]]
    context = next(tokens for min_vram, tokens in choice["context"] if node["vram_gb"] >= min_vram)
    item = {"role": role, "choice": choice["id"], "node": node_key, "engine": engine["name"],
            "version": engine["version"], "recipe": engine["recipe"], "model": choice["model"],
            "model_id": choice["model_id"], "tested": choice["tested"], "context": context,
            "output": catalog["floor"]["output"], "port": PORTS[role]}
    if engine.get("native_thinking_budget"):
        item["thinking_budget"] = catalog["floor"]["thinking_budget"]
    return item


def warnings_for(catalog: dict, services: list[dict], nodes: dict) -> list[str]:
    choices = {c["id"]: c for c in catalog["choices"]}
    out = []
    for svc in services:
        choice = choices[svc["choice"]]
        used = [nodes["head"], nodes["peer"]] if choice["topology"] == "dual" else [nodes[svc["node"]]]
        for node in used:
            if node["disk_free_gb"] < choice["disk_gb"]:
                out.append(f"{node['name']}: about {choice['disk_gb']} GB of disk needed, {node['disk_free_gb']} GB free")
        if choice["topology"] == "dual":
            if any(max(node["nics_mbps"], default=0) < 2500 for node in used):
                out.append("use a link of 2.5 GbE or faster between the PCs (direct cable preferred)")
        if choice["engine"] == "maya-ds4" and any(node["oomd_active"] for node in used):
            out.append("systemd-oomd is active: the DS4 preflight and launchers refuse to run with it")
        if catalog["engines"][choice["engine"]].get("build_from_source"):
            for node in used:
                tools = node.get("tools") or {}
                if tools:
                    missing = [t for t in ("git", "cmake", "gcc", "nvcc") if not tools.get(t)]
                    if missing:
                        out.append(f"{node['name']}: building {choice['engine']} from source needs {', '.join(missing)}")
        if choice["tested"] == "none":
            out.append(f"{choice['id']} has not been run on real hardware: tell the user before relying on it")
        out += [note for note in choice["notes"] if note not in out]
    return list(dict.fromkeys(out))


def recommend(probes: list[dict], catalog: dict | None = None) -> dict:
    catalog = catalog or load_catalog()
    facts = [node_facts(probe) for probe in probes]
    # The head is the PC with more RAM, then the newer GPU, then more VRAM.
    facts.sort(key=lambda n: (round(n["ram_gb"]), version(n["compute_cap"]), n["vram_gb"]), reverse=True)
    head = facts[0]
    peer = facts[1] if len(facts) > 1 else None
    nodes = {"head": head, "peer": peer}
    choices = {c["id"]: c for c in catalog["choices"]}
    plans, rejected = [], {}

    def add(plan_id, mode, priority, services):
        plans.append({"id": plan_id, "mode": mode, "priority": priority, "services": services,
                      "warnings": warnings_for(catalog, services, nodes)})

    if peer is None:
        for choice in catalog["choices"]:
            if choice["topology"] != "single":
                continue
            reasons = blockers(catalog, choice, head)
            if reasons:
                rejected[choice["id"]] = reasons
            else:
                add(choice["id"], "single-model", choice["priority"],
                    [service(catalog, "primary", choice, "head", head)])
    else:
        for choice in catalog["choices"]:
            if choice["topology"] != "dual":
                continue
            reasons = blockers(catalog, choice, head, peer)
            if reasons:
                rejected[choice["id"]] = reasons
            else:
                add(choice["id"], "single-model", choice["priority"],
                    [service(catalog, "primary", choice, "head", head)])

        def first(ids, node):
            return next((choices[i] for i in ids if not blockers(catalog, choices[i], node)), None)

        primary = first(catalog["dual_agent"]["primary"], head)
        sub = first(catalog["dual_agent"]["subagent"], peer)
        if primary and sub:
            add(f"dual-agent:{primary['id']}+{sub['id']}", "dual-agent", DUAL_AGENT_PRIORITY,
                [service(catalog, "primary", primary, "head", head),
                 service(catalog, "subagent", sub, "peer", peer)])
        else:
            rejected["dual-agent"] = ["no primary fits the head" if not primary else "no sub-agent fits the peer"]
    plans.sort(key=lambda p: p["priority"], reverse=True)
    keys = ("name", "vram_gb", "compute_cap", "ram_gb", "disk_free_gb")
    return {"topology": "dual" if peer else "single", "nodes": [{k: n[k] for k in keys} for n in facts],
            "plans": plans, "rejected": rejected, "_facts": nodes}


def fill(template: str, node: dict, is_head: bool) -> str:
    ram = node["ram_gb"]
    # Expert cache sizes the DS4 split was run with: 44 GB on a 64 GB head, 22 GB on a 32 GB peer.
    if is_head:
        ssd_cache = 44 if ram >= 60 else max(8, int(ram) - 20)
    else:
        ssd_cache = 22 if ram >= 30 else max(8, int(ram) - 10)
    values = {"home": node["home"], "deploy": node["home"] + "/strata-deploy",
              "cuda_arch": node["compute_cap"].replace(".", ""), "ssd_cache": str(ssd_cache)}
    return re.sub(r"\{(home|deploy|cuda_arch|ssd_cache)\}", lambda m: values[m.group(1)], template)


def build_profile(plan: dict, nodes: dict, catalog: dict | None = None, lan: bool = False) -> dict:
    catalog = catalog or load_catalog()
    choices = {c["id"]: c for c in catalog["choices"]}
    steps, endpoints, tunnels = [], [], []
    sessions = {"head": [], "peer": []}
    # Two probes taken without --name cannot tell which host the back PC is.
    unnamed = nodes["peer"] is not None and nodes["head"]["name"] == nodes["peer"]["name"] == "local"
    addresses = {"head": "<FRONT_NODE_IP>" if nodes["peer"] else "<NODE_IP>", "peer": "<BACK_NODE_IP>"}
    for svc in plan["services"]:
        for step in choices[svc["choice"]]["steps"]:
            # A one-PC recipe placed on the peer (the sub-agent) runs there.
            where = step["node"] if svc["node"] == "head" else "peer"
            node = nodes[where]
            session = step["session"] + ("-sub" if svc["role"] == "subagent" else "")
            port = svc["port"] if step["wait_port"] == PORTS["primary"] else step["wait_port"]
            host = "<BACK_NODE_HOST>" if unnamed and where == "peer" else node["name"]
            env = {"ST_REPO": node["repo"], **{k: fill(v, node, where == "head") for k, v in step["env"].items()}}
            if lan and step["wait_port"] == PORTS["primary"]:   # HTTP steps only; part and RPC ports stay as they are
                env["BIND_HOST"] = "0.0.0.0"
                env["API_KEY_FILE"] = node["home"] + "/.config/strata-tunnel/api.key"
            steps.append({"host": host, "session": session, "role": svc["role"],
                          "cmd": f'exec "$ST_REPO/{step["script"]}"', "wait_port": port, "env": env})
            sessions[where].append(session)
        address = addresses[svc["node"]] if lan else "127.0.0.1"
        endpoint = {"role": svc["role"], "model_id": svc["model_id"],
                    "base_url": f"http://{address}:{svc['port']}", "context": svc["context"],
                    "output": svc["output"], "vision": False}
        if "thinking_budget" in svc:
            endpoint["thinking_budget"] = svc["thinking_budget"]
        endpoints.append(endpoint)
        if svc["node"] == "peer" and not lan:
            tunnels.append({"host": steps[-1]["host"], "remote": svc["port"], "local": svc["port"]})
    profile = {"desc": ", ".join(f"{s['model']} on {s['engine']} {s['version']} ({s['role']})" for s in plan["services"]),
               "mode": plan["mode"], "kill_sessions_front": sessions["head"], "kill_sessions_back": sessions["peer"],
               "steps": steps, "endpoints": endpoints}
    if tunnels:
        profile["tunnels"] = tunnels
    split = any(choices[s["choice"]]["topology"] == "dual" for s in plan["services"])
    return {"settings": {"port_wait_timeout_s": 900 if split else 240, "vram_safe_mib": 500},
            "profiles": {re.sub(r"[^A-Za-z0-9_-]+", "_", plan["id"]): profile}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--probe", action="append", required=True, help="probe.py output; give two files for two PCs")
    parser.add_argument("--pick", default="", help="plan id to write (default: the first)")
    parser.add_argument("--lan", action="store_true",
                        help="write the profile for direct LAN access (BIND_HOST and a key file), not loopback")
    parser.add_argument("--write-profile", default="", help="write the initial profile.toml here")
    parser.add_argument("--force", action="store_true", help="replace an existing profile (loses your tuning)")
    args = parser.parse_args()
    if len(args.probe) > 2:
        parser.error("one or two --probe files")
    catalog = load_catalog()
    result = recommend([json.loads(pathlib.Path(p).read_text(encoding="utf-8-sig")) for p in args.probe], catalog)
    facts = result.pop("_facts")
    if args.write_profile:
        plan = next((p for p in result["plans"] if not args.pick or p["id"] == args.pick), None)
        if plan is None:
            sys.exit(f"no such plan: {args.pick or '(none fits this hardware)'}")
        target = pathlib.Path(args.write_profile)
        if target.exists() and not args.force:
            sys.exit(f"{target} exists: edit it, or pass --force to replace it")
        data = build_profile(plan, facts, catalog, lan=args.lan)
        target.write_text(profiles.dumps(data), encoding="utf-8")
        result["profile"] = {"path": str(target), "plan": plan["id"],
                             "to_fill": sorted(set(profiles.PLACEHOLDER.findall(profiles.dumps(data))))}
        if args.lan:
            result["profile"]["lan"] = "create API_KEY_FILE on each serving PC; allow the port only from your clients"
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["plans"] else 1


if __name__ == "__main__":
    sys.exit(main())
