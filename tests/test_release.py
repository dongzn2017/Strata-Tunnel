import hashlib
import http.server
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import tomllib
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))
import plan  # noqa: E402
import probe  # noqa: E402
import profiles  # noqa: E402
import stage  # noqa: E402

RECIPE = ROOT / "recipes" / "maya-v1.2.48-ds4"
CATALOG = json.loads((ROOT / "catalog" / "catalog.json").read_text(encoding="utf-8"))
DS4_EXAMPLE = RECIPE / "dual_ds4.profile.example.toml"
AGENT_EXAMPLE = ROOT / "examples" / "dual-agent.profile.toml"
AGENT_PLAN = "dual-agent:basalt-mistral5+polystrata-qwen4"
# Documentation ranges (192.0.2.0/24), loopback and the wildcard are the only addresses allowed.
ALLOWED_IP = re.compile(r"^(?:127\.|192\.0\.2\.|0\.0\.0\.0$|255\.255\.255\.255$)")
PRIVATE = {
    "private IPv4": r"\b(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2})\b",
    "personal home path": r"/home/(?!user\b)[a-z_][a-z0-9_-]+|[A-Za-z]:\\+Users\\+(?!<)\w+",
    "local mount or work path": r"/mnt/[a-z0-9]+|[A-Za-z]:\\+Work\\",
    "personal host or username": r"\b(?:VicBox|vic5070)\b",
    "token or key": r"\b(?:hf_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,})|-----BEGIN [A-Z ]*PRIVATE KEY",
}
# Variables a launcher reads; cleared so the machine running the tests cannot change the result.
OURS = re.compile(
    r"^(ST_|MAYA_|STRATA_|BASALT_|LLAMA_|RPC_|DS4_|MODEL_|MMPROJ_|CUDA_ARCH|PYTHON_BIN|BIND_HOST|API_KEY_FILE|THINKING_BUDGET|REASONING_EFFORT)"
)


def repo_files() -> list[pathlib.Path]:
    listed = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                            cwd=ROOT, capture_output=True, check=True).stdout.decode("utf-8")
    return sorted(ROOT / name for name in listed.split("\0") if name and (ROOT / name).is_file())


def text_of(path: pathlib.Path) -> str | None:
    data = path.read_bytes()
    return None if b"\0" in data else data.decode("utf-8")


def code_of(path: pathlib.Path) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def attribute(name: str, path: pathlib.Path) -> str:
    out = subprocess.run(["git", "check-attr", name, "--", path.relative_to(ROOT).as_posix()],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return out.rsplit(": ", 1)[1].strip()


def find_bash() -> str | None:
    if os.name != "nt":
        return shutil.which("bash")
    git = shutil.which("git")
    candidate = pathlib.Path(git).resolve().parents[1] / "bin" / "bash.exe" if git else None
    return str(candidate) if candidate and candidate.is_file() else None


def clean_env() -> dict:
    return {k: v for k, v in os.environ.items() if not OURS.match(k)}


def machine(name="local", mib=12288, cap="8.6", ram=31.2, glibc="2.39", nic=5000, system="linux"):
    gpu = {"name": "gpu", "vram_total_mib": mib, "vram_used_mib": 0, "compute_cap": cap, "driver": "580.95.05"}
    return {"schema_version": 1, "name": name, "os": system, "glibc": glibc, "gpus": [gpu], "ram_total_gb": ram,
            "disk_free_gb": 900.0, "nics_mbps": [nic], "oomd_active": False,
            "home": "/home/user", "repo": "/home/user/Strata-Tunnel"}


BOX_3060 = machine()
BOX_5070 = machine(mib=12227, cap="12.0", ram=62.4)
BOX_3090 = machine(mib=24576, ram=62.7)
BACK_3060 = machine(name="gpu-back")


def ids(result: dict) -> list[str]:
    return [p["id"] for p in result["plans"]]


def built(probes: list[dict], plan_id: str, lan: bool = False) -> dict:
    result = plan.recommend(probes)
    chosen = next(p for p in result["plans"] if p["id"] == plan_id)
    return plan.build_profile(chosen, result["_facts"], lan=lan)


def only_profile(data: dict) -> dict:
    return next(iter(data["profiles"].values()))


SCRIPTS = [p for p in repo_files() if p.suffix == ".sh"]
SOURCED = {"common.sh", "lib.sh"}


class TestRelease(unittest.TestCase):
    def test_no_private_addresses_paths_or_keys(self):
        hits = []
        for path in repo_files():
            # Upstream licence texts and this pattern list are not ours to rewrite.
            if path == pathlib.Path(__file__).resolve() or path.parent.name == "licenses":
                continue
            text = text_of(path)
            if text is None:
                continue
            for label, pattern in PRIVATE.items():
                hits += [f"{path.relative_to(ROOT)}: {label}: {m.group(0)}" for m in re.finditer(pattern, text)]
            hits += [f"{path.relative_to(ROOT)}: address: {ip}" for ip in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text)
                     if not ALLOWED_IP.match(ip)]
        self.assertEqual(hits, [])

    def test_process_management_tools_stay_removed(self):
        for name in ("agent/control.py", "agent/hostops.py", "agent/remote.py", "agent/monitor.py",
                     "assets/monitor.html", "scripts/smoke_hosts.py", "ecosystem.json", "fetch-companion.py"):
            self.assertFalse((ROOT / name).exists(), name)

    def test_nothing_starts_a_background_process(self):
        for path in SCRIPTS:
            self.assertNotRegex(code_of(path), r"\b(nohup|setsid|disown)\b|(?m:(?<!&)&\s*$)", path.name)
        for path in repo_files():
            if path.suffix == ".py" and path.parent.name != "tests":
                self.assertNotRegex(code_of(path), r"Popen|start_new_session|DETACHED_PROCESS|\bnohup\b|\bsetsid\b",
                                    path.name)

    def test_line_endings_and_attributes(self):
        for path in repo_files():
            if text_of(path) is None:
                continue
            if path.suffix == ".patch":
                self.assertEqual(attribute("text", path), "unset", path.name)
            elif path.parent.name != "licenses" and path.name != "LICENSE":
                self.assertEqual(attribute("eol", path), "lf", path.name)
                self.assertNotIn(b"\r\n", path.read_bytes(), str(path.relative_to(ROOT)))

    def test_shell_scripts_are_executable_in_git(self):
        staged = subprocess.run(["git", "ls-files", "-s", "--", "*.sh"], cwd=ROOT,
                                capture_output=True, text=True, check=True).stdout.splitlines()
        modes = {line.split("\t")[1]: line.split()[0] for line in staged}
        for path in SCRIPTS:
            name = path.relative_to(ROOT).as_posix()
            self.assertEqual(modes.get(name), "100644" if path.name in SOURCED else "100755", name)

    def test_shell_scripts_parse(self):
        bash = find_bash()
        if not bash:
            self.skipTest("bash not available")
        for path in SCRIPTS:
            run = subprocess.run([bash, "-n", path.as_posix()], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, f"{path.name}: {run.stderr}")

    def test_launchers_are_foreground_and_loopback_by_default(self):
        for path in SCRIPTS:
            if not path.name.startswith("run_"):
                continue
            code = code_of(path)
            self.assertRegex(code, r"(?m)^exec ", path.name)
            if "--host " in code:
                self.assertRegex(code, r"(?:MAYA_HTTP_HOST|BIND_HOST):-127\.0\.0\.1", path.name)
                self.assertRegex(code, r"require_strong_key|without MAYA_API_KEY", path.name)
        for path in repo_files():
            if path.suffix in (".toml", ".env", ".md"):
                self.assertNotRegex(path.read_text(encoding="utf-8"),
                                    r"MAYA_HTTP_HOST\s*=\s*[\"']?0\.0\.0\.0", path.name)
            if path.suffix == ".env":
                self.assertNotRegex(code_of(path), r"(?m)^\s*(export\s+)?(BIND_HOST|RPC_BIND)=[\"']?0\.0\.0\.0", path.name)
            if path.suffix == ".toml":   # an example that listens beyond loopback must name a key file
                for profile in tomllib.loads(path.read_text(encoding="utf-8"))["profiles"].values():
                    for step in profile["steps"]:
                        if not step.get("env", {}).get("BIND_HOST", "127.0.0.1").startswith("127."):
                            self.assertIn("API_KEY_FILE", step["env"], path.name)

    def test_scripts_never_assign_injected_values(self):
        for path in [*SCRIPTS, *(p for p in repo_files() if p.suffix == ".env")]:
            self.assertNotRegex(code_of(path), r"(?m)^\s*(export\s+)?ST_[A-Z_]+=", path.name)

    def test_front_refuses_lan_without_key(self):
        bash = find_bash()
        if not bash:
            self.skipTest("bash not available")
        env = clean_env()
        env.update(MAYA_ROOT="/nonexistent", MODEL_DIR="/nonexistent", CUDA_ARCH="120")
        lan = {**env, "MAYA_HTTP_HOST": "0.0.0.0"}
        launcher = (RECIPE / "scripts/run_ds4_front_serve.sh").as_posix()
        cases = [(lan, "", []), (lan, "short", []), (lan, "a" * 16 + ",b", []), ({**env, "BIND_HOST": "0.0.0.0"}, "", []),
                 (env, "", ["--host", "0.0.0.0"]), (env, "", ["--host=0.0.0.0"]), (env, "", ["--api-key", "x"]),
                 (env, "", ["--port", "1"])]
        for environment, key, extra in cases:
            run = subprocess.run([bash, launcher, *extra], env={**environment, "MAYA_API_KEY": key},
                                 capture_output=True, text=True, timeout=60)
            self.assertNotEqual(run.returncode, 0)
            self.assertIn("MAYA_API_KEY", run.stderr, (key, extra))

    def test_json_and_toml_templates_parse(self):
        for path in repo_files():
            if path.suffix == ".json":
                json.loads(path.read_text(encoding="utf-8"))
            if path.suffix == ".toml":
                data = tomllib.loads(path.read_text(encoding="utf-8"))
                for profile in data["profiles"].values():
                    self.assertTrue(profile["steps"] and profile["endpoints"], path.name)

    def test_front_config_renders_every_placeholder(self):
        template = RECIPE / "ds4_front.example.json"
        text = template.read_text(encoding="utf-8")
        names = set(re.findall(r"\$\{([A-Z0-9_]+)(?::int)?\}", text))
        numbers = set(re.findall(r"\$\{([A-Z0-9_]+):int\}", text))
        launcher = (RECIPE / "scripts/run_ds4_front_serve.sh").read_text(encoding="utf-8")
        for name in names:
            self.assertRegex(launcher, rf"\b(export[^\n]*\b{name}\b|need_env[^\n]*\b{name}\b)", name)
        with tempfile.TemporaryDirectory() as folder:
            out = pathlib.Path(folder) / "front.json"
            env = {**os.environ, **{n: "4096" if n in numbers else f'value "{n}" \\ here' for n in names}}
            command = [sys.executable, str(RECIPE / "scripts/render_config.py"), str(template), str(out)]
            subprocess.run(command, env=env, check=True)
            rendered = json.loads(out.read_text(encoding="utf-8"))
            self.assertNotIn("${", json.dumps(rendered))
            self.assertIn('value "MAYA_BACK_IP"', rendered["args"][3])
            self.assertEqual(rendered["thinking_budget"], 4096)
            env.pop("MAYA_BACK_IP")
            missing = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(missing.returncode, 1)
            self.assertIn("MAYA_BACK_IP", missing.stderr)

    def test_weights_are_pinned_and_requirements_stay_portable(self):
        entries = [line for line in (RECIPE / "weights.sha256").read_text(encoding="utf-8").split("\n") if line]
        self.assertEqual(len(entries), 9)
        for line in entries:
            self.assertRegex(line, r"^[0-9a-f]{64}  (Maya-XS|dspark|vision)/[\w.\-]+$")
        lines = (RECIPE / "requirements.txt").read_text(encoding="utf-8").splitlines()
        wanted = [line for line in lines if line and not line.startswith("#")]
        self.assertEqual({re.match(r"[a-z0-9-]+", w).group(0) for w in wanted},
                         {"jinja2", "markupsafe", "regex", "numpy", "pillow", "jsonschema"})
        self.assertNotIn("==", "".join(wanted))
        self.assertIn("numpy>=1.26,<3", wanted)
        self.assertIn("jsonschema>=4.18,<5", wanted)

    def test_build_and_launch_use_cuda_arch(self):
        for path in [*RECIPE.rglob("*.sh"), RECIPE / "ds4_front.example.json"]:
            self.assertNotRegex(path.read_text(encoding="utf-8"), r"build-sm\d", path.name)

    def test_markdown_links_resolve(self):
        def slug(heading: str) -> str:
            return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")

        broken = []
        for path in repo_files():
            if path.suffix != ".md":
                continue
            prose = re.sub(r"```.*?```", "", path.read_text(encoding="utf-8"), flags=re.S)
            for target in re.findall(r"\]\(([^)\s]+)\)|<img[^>]+src=\"([^\"]+)\"", prose):
                link = target[0] or target[1]
                if re.match(r"https?://|mailto:", link):
                    continue
                file_part, _, anchor = link.partition("#")
                destination = (path.parent / file_part).resolve() if file_part else path
                if not destination.exists():
                    broken.append(f"{path.name}: {link}")
                elif anchor:
                    headings = re.findall(r"(?m)^#{1,6} +(.+)$", destination.read_text(encoding="utf-8"))
                    if anchor not in {slug(h) for h in headings}:
                        broken.append(f"{path.name}: {link}")
        self.assertEqual(broken, [])

    def test_ready_check_needs_expected_model_and_right_answers(self):
        script = RECIPE / "scripts" / "check_ready.py"
        server = (
            "import http.server, json, sys\n"
            "mode = sys.argv[1]\n"
            "class H(http.server.BaseHTTPRequestHandler):\n"
            "    def reply(self, code, data):\n"
            "        body = json.dumps(data).encode(); self.send_response(code); self.end_headers(); self.wfile.write(body)\n"
            "    def do_GET(self):\n"
            "        self.reply(200, {'data': [{'id': 'other' if mode == 'othermodel' else 'ds4-1214-maya-xs'}]})\n"
            "    def do_POST(self):\n"
            "        body = self.rfile.read(int(self.headers['Content-Length'])).decode()\n"
            "        if 'image_url' in body and mode == 'textonly': return self.reply(400, {'error': 'no vision'})\n"
            "        text = 'garbage' if mode == 'wrong' else ('red' if 'image_url' in body else '42')\n"
            "        self.reply(200, {'choices': [{'message': {'content': text}}]})\n"
            "    def log_message(self, *a): pass\n"
            "s = http.server.HTTPServer(('127.0.0.1', 0), H)\n"
            "print(s.server_port, flush=True)\n"
            "s.serve_forever()\n"
        )
        cases = [("ok", [], 0), ("ok", ["--vision"], 0), ("textonly", [], 0), ("textonly", ["--vision"], 1),
                 ("wrong", [], 1), ("othermodel", [], 1)]
        for mode, extra, code in cases:
            fake = subprocess.Popen([sys.executable, "-c", server, mode], stdout=subprocess.PIPE, text=True)
            try:
                port = fake.stdout.readline().strip()
                run = subprocess.run([sys.executable, str(script), "--base", f"http://127.0.0.1:{port}",
                                      "--timeout", "20", *extra], capture_output=True, text=True, timeout=60)
                self.assertEqual(run.returncode, code, (mode, extra, run.stdout + run.stderr))
                self.assertEqual("READY" in run.stdout.split(), code == 0)
            finally:
                fake.terminate()
                fake.wait()
                fake.stdout.close()


class TestCatalog(unittest.TestCase):
    def test_engines_and_weights_are_pinned(self):
        for key, engine in CATALOG["engines"].items():
            self.assertRegex(engine["commit"], r"^[0-9a-f]{40}$", key)
            self.assertTrue((ROOT / engine["recipe"] / "README.md").is_file(), key)
            for asset in [engine[name] for name in ("asset", "signature") if name in engine]:
                self.assertTrue(asset["url"].startswith("https://"), key)
                self.assertIn(f"/download/{engine['version']}/", asset["url"])
                self.assertRegex(asset["sha256"], r"^[0-9a-f]{64}$")
        for choice in CATALOG["choices"]:
            for weight in choice["weights"] + choice.get("vision_weights", []):
                self.assertRegex(weight["revision"], r"^[0-9a-f]{40}$", choice["id"])
                self.assertRegex(weight["sha256"], r"^[0-9a-f]{64}$", choice["id"])
                self.assertGreater(weight["size"], 0)

    def test_engine_and_model_matrix(self):
        def models(engines, topology):
            return {c["model_id"] for c in CATALOG["choices"] if c["engine"] in engines and c["topology"] == topology}

        self.assertEqual(models({"basalt"}, "single"), {"qwen4-35b-a3b", "mistral-5-nano", "hy4.1-flash"})
        self.assertEqual(models({"strata", "polystrata"}, "single"),
                         {"qwen4-35b-a3b", "mistral-5-nano", "muse-glimmer-1.5-30b"})
        self.assertEqual(models({"llamacpp-rpc"}, "dual"), {"muse-glimmer-1.5-30b"})
        self.assertEqual(models({"strata", "polystrata", "basalt", "mayaengine"}, "dual"), set())
        self.assertEqual(models({"maya-ds4"}, "dual"), {"ds4-1214-maya-xs"})
        self.assertEqual(models({"maya-ds4"}, "single"), set())
        self.assertEqual(CATALOG["engines"]["basalt"]["version"], "v0.12.0")
        self.assertEqual(CATALOG["engines"]["polystrata"]["version"], "v0.2.20-poly.20")
        self.assertEqual(CATALOG["engines"]["strata"]["version"], "v0.2.49")
        self.assertEqual(CATALOG["engines"]["llamacpp-rpc"]["version"], "b13800")
        self.assertEqual(CATALOG["engines"]["maya-ds4"]["version"], "v1.2.48")
        self.assertEqual(CATALOG["engines"]["mayaengine"]["version"], "v2.0.4")
        self.assertEqual(CATALOG["engines"]["mayaengine"]["recipe"], "recipes/maya-v2-single")
        self.assertNotRegex(json.dumps(CATALOG).lower(), "glm|venus")
        for key, engine in CATALOG["engines"].items():
            self.assertEqual(engine["native_thinking_budget"], key in ("maya-ds4", "mayaengine"), key)
        for path in repo_files():
            if path == pathlib.Path(__file__).resolve():
                continue
            text = text_of(path)
            if text is not None:
                self.assertNotIn("maya-v2.0.3-single", text, str(path.relative_to(ROOT)))

    def test_setup_scripts_pin_what_the_catalog_pins(self):
        engines = CATALOG["engines"]

        def script(path):
            return (ROOT / path).read_text(encoding="utf-8")

        strata = script("recipes/strata/scripts/setup_strata.sh")
        for key in ("polystrata", "strata"):
            self.assertRegex(strata, rf"TAG={re.escape(engines[key]['version'])}\n\s*COMMIT={engines[key]['commit']}\n")
        llama, ds4 = engines["llamacpp-rpc"], engines["maya-ds4"]
        self.assertIn(f"TAG={llama['version']}\nCOMMIT={llama['commit']}\n",
                      script("recipes/strata/rpc-llamacpp/scripts/build_llamacpp.sh"))
        self.assertIn(f'MAYA_TAG="{ds4["version"]}"\nMAYA_COMMIT="{ds4["commit"]}"\n',
                      script("recipes/maya-v1.2.48-ds4/scripts/common.sh"))
        maya2 = engines["mayaengine"]
        self.assertIn(f"TAG={maya2['version']}\nCOMMIT={maya2['commit']}\n",
                      script("recipes/maya-v2-single/scripts/install_maya.sh"))

    def test_choices_meet_the_floor_and_their_env_is_read(self):
        floor = CATALOG["floor"]
        self.assertGreaterEqual(floor["context"], 65536)
        self.assertGreaterEqual(floor["output"], 16384)
        self.assertGreaterEqual(floor["thinking_budget"], 4096)
        known = {c["id"] for c in CATALOG["choices"]}
        self.assertLessEqual(set(CATALOG["dual_agent"]["primary"] + CATALOG["dual_agent"]["subagent"]), known)
        for choice in CATALOG["choices"]:
            self.assertIn(choice["tested"], {"maintainer", "history", "none"}, choice["id"])
            self.assertTrue(all(tokens >= floor["context"] for _, tokens in choice["context"]), choice["id"])
            self.assertEqual(choice["context"][-1][0], 0, choice["id"])
            for step in choice["steps"]:
                script = ROOT / step["script"]
                self.assertTrue(script.is_file() and script.name.startswith("run_"), step["script"])
                source = "".join(p.read_text(encoding="utf-8") for p in script.parent.iterdir() if p.is_file())
                for name in step["env"]:
                    self.assertRegex(source, rf"\b{name}\b", (choice["id"], name))

    def test_profile_paths_match_where_stage_puts_files(self):
        for choice in CATALOG["choices"]:
            items = stage.items_for(CATALOG, choice, pathlib.PurePosixPath("/d"), vision=True)
            placed = {i["file"].as_posix() for i in items} | {i["unpack_to"].as_posix() for i in items if i["unpack_to"]}
            for step in choice["steps"]:
                for key in ("MODEL_PATH", "MMPROJ_PATH", "BASALT_HOME", "MAYA_INSTALLER"):
                    if key in step["env"]:
                        self.assertIn(step["env"][key].replace("{deploy}", "/d"), placed, (choice["id"], key))


class TestPlanner(unittest.TestCase):
    def test_single_12gb(self):
        result = plan.recommend([BOX_3060])
        self.assertEqual(ids(result)[0], "polystrata-qwen4")
        self.assertEqual(result["plans"][0]["services"][0]["context"], 131072)
        self.assertFalse([i for i in ids(result) if i.startswith("basalt")])
        blackwell = plan.recommend([BOX_5070])
        self.assertEqual(ids(blackwell)[0], "basalt-qwen4")
        self.assertIn("basalt-mistral5", ids(blackwell))
        # A 64 GB PC runs Hy4.1 from the STQ pack; NVFP4 needs 96 GB.
        self.assertIn("basalt-hy41-stq", ids(blackwell))
        self.assertIn("basalt-hy41", blackwell["rejected"])

    def test_untested_plans_say_so(self):
        plans = {p["id"]: p for p in plan.recommend([BOX_5070])["plans"]}
        self.assertEqual(plans["basalt-qwen4"]["services"][0]["tested"], "maintainer")
        self.assertFalse([w for w in plans["basalt-qwen4"]["warnings"] if "not been run" in w])
        self.assertTrue([w for w in plans["strata-muse"]["warnings"] if "not been run" in w])

    def test_single_24gb(self):
        result = plan.recommend([BOX_3090])
        self.assertEqual(ids(result)[0], "polystrata-qwen4")
        self.assertEqual(result["plans"][0]["services"][0]["context"], 262144)
        self.assertIn("strata-mistral5-ultra", ids(result))
        self.assertIn("compute capability", result["rejected"]["basalt-qwen4"][0])

    def test_5070_plus_3060(self):
        for probes in ([BOX_5070, BACK_3060], [BACK_3060, BOX_5070]):
            result = plan.recommend(probes)
            first = result["plans"][0]
            self.assertEqual((first["id"], first["mode"]), ("maya-ds4-dual", "single-model"))
            agents = next(p for p in result["plans"] if p["mode"] == "dual-agent")
            self.assertEqual([(s["choice"], s["node"], s["port"]) for s in agents["services"]],
                             [("basalt-mistral5", "head", 8080), ("polystrata-qwen4", "peer", 8081)])
            self.assertIn("llamacpp-rpc-muse", ids(result))

    def test_limits_rule_choices_out(self):
        self.assertEqual(ids(plan.recommend([machine(ram=23.4)])), ["polystrata-qwen4-lite"])
        old_glibc = plan.recommend([machine(mib=12227, cap="12.0", ram=62.4, glibc="2.35")])
        self.assertEqual(ids(old_glibc)[0], "polystrata-qwen4")
        self.assertFalse([i for i in ids(old_glibc) if i.startswith("basalt")])
        self.assertIn("glibc 2.35 < 2.38", " ".join(old_glibc["rejected"]["basalt-qwen4"]))
        no_nvcc = {**BOX_5070, "tools": {"git": "2.43", "cmake": "", "gcc": "", "nvcc": ""}}
        maya_plan = next(p for p in plan.recommend([no_nvcc])["plans"] if p["id"] == "maya2-mistral5-s")
        self.assertTrue(any("cmake, gcc, nvcc" in w for w in maya_plan["warnings"]))
        self.assertEqual(ids(plan.recommend([machine(system="windows")])), [])
        small = plan.recommend([BOX_5070, machine(name="gpu-back", mib=8192)])
        self.assertNotIn("maya-ds4-dual", ids(small))

    def test_cli_never_overwrites_a_tuned_profile(self):
        with tempfile.TemporaryDirectory() as folder:
            probe_file, target = pathlib.Path(folder, "p.json"), pathlib.Path(folder, "profile.toml")
            probe_file.write_text(json.dumps(BOX_3060), encoding="utf-8-sig")
            command = [sys.executable, str(ROOT / "agent/plan.py"), "--probe", str(probe_file),
                       "--write-profile", str(target)]
            subprocess.run(command, check=True, capture_output=True)
            target.write_text(target.read_text(encoding="utf-8") + "# tuned\n", encoding="utf-8")
            again = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(again.returncode, 0)
            self.assertIn("# tuned", target.read_text(encoding="utf-8"))

    def test_probe_parses_gpus_and_runs_from_stdin(self):
        gpus = probe.parse_nvidia_smi("RTX 3060, 12288, 10, 8.6, 580.95.05\nnoise\n")
        self.assertEqual((gpus[0]["vram_total_mib"], gpus[0]["compute_cap"]), (12288, "8.6"))
        script = (ROOT / "agent/probe.py").read_text(encoding="utf-8")
        run = subprocess.run([sys.executable, "-", "--name", "back"], input=script, capture_output=True,
                             text=True, encoding="utf-8", timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)
        found = json.loads(run.stdout)
        self.assertEqual((found["name"], found["repo"]), ("back", ""))
        self.assertGreater(found["ram_total_gb"], 0)


class TestProfile(unittest.TestCase):
    def test_every_recommendation_writes_a_valid_round_tripping_profile(self):
        big = machine(mib=32607, cap="12.0", ram=127.0)
        choices = {c["id"]: c for c in CATALOG["choices"]}
        for probes in ([BOX_3060], [BOX_3090], [BOX_5070], [big], [BOX_5070, BACK_3060], [big, BACK_3060]):
            result = plan.recommend(probes)
            self.assertTrue(result["plans"])
            for item in result["plans"]:
                data = plan.build_profile(item, result["_facts"])
                self.assertEqual(profiles.validate(data, allow_placeholders=True), [], item["id"])
                self.assertEqual(tomllib.loads(profiles.dumps(data)), data, item["id"])
                profile = only_profile(data)
                for svc, ep in zip(item["services"], profile["endpoints"]):
                    is_maya = CATALOG["engines"][choices[svc["choice"]]["engine"]]["native_thinking_budget"]
                    self.assertEqual("thinking_budget" in ep, is_maya, (item["id"], svc["choice"]))
                    if is_maya:
                        self.assertEqual(ep["thinking_budget"], 4096)
                for number, step in enumerate(profile["steps"]):
                    self.assertEqual(profiles.step_env(profile, number)["ST_PORT"], str(step["wait_port"]))

    def test_examples_match_what_the_planner_writes(self):
        for plan_id, path in (("maya-ds4-dual", DS4_EXAMPLE), (AGENT_PLAN, AGENT_EXAMPLE)):
            example = profiles.load(path)
            self.assertEqual(profiles.validate(example, allow_placeholders=True), [], path.name)
            self.assertTrue(profiles.validate(example), "placeholders must block a launch")
            shown, written = only_profile(example), only_profile(built([BOX_5070, BACK_3060], plan_id))
            self.assertEqual(shown["endpoints"], written["endpoints"], path.name)
            self.assertEqual([sorted(s["env"]) for s in shown["steps"]],
                             [sorted(s["env"]) for s in written["steps"]], path.name)

    def test_lan_profiles_open_only_the_http_servers_with_a_key(self):
        cases = (([BOX_5070, BACK_3060], AGENT_PLAN), ([BOX_5070, BACK_3060], "maya-ds4-dual"),
                 ([BOX_5070, BACK_3060], "llamacpp-rpc-muse"), ([BOX_3060], "polystrata-qwen4"))
        for probes, plan_id in cases:
            data = built(probes, plan_id, lan=True)
            self.assertEqual(profiles.validate(data, allow_placeholders=True), [], plan_id)
            profile = only_profile(data)
            self.assertNotIn("tunnels", profile)
            for step in profile["steps"]:
                http = step["wait_port"] in (8080, 8081)
                self.assertEqual(step["env"].get("BIND_HOST"), "0.0.0.0" if http else None, plan_id)
                self.assertEqual("API_KEY_FILE" in step["env"], http, plan_id)
            for endpoint in profile["endpoints"]:
                self.assertRegex(endpoint["base_url"], r"^http://<(FRONT_|BACK_)?NODE_IP>:808[01]$")

    def test_dual_agent_example_documents_a_working_lan_variant(self):
        text = AGENT_EXAMPLE.read_text(encoding="utf-8")
        text = re.sub(r"(?m)^base_url = .*\n# (base_url = .*)$", r"\1", text)
        text = re.sub(r"(?m)^# ((?:BIND_HOST|API_KEY_FILE) = .*)$", r"\1", text)
        data = tomllib.loads(text[:text.index("# Option A only.")])
        self.assertEqual(profiles.validate(data, allow_placeholders=True), [])
        shown, written = only_profile(data), only_profile(built([BOX_5070, BACK_3060], AGENT_PLAN, lan=True))
        self.assertEqual(shown["endpoints"], written["endpoints"])
        self.assertEqual([sorted(s["env"]) for s in shown["steps"]], [sorted(s["env"]) for s in written["steps"]])

    def test_validation_rejects_broken_profiles(self):
        data = built([BOX_5070, BACK_3060], AGENT_PLAN)

        def errors(change):
            copy = json.loads(json.dumps(data))
            change(only_profile(copy))
            return " ".join(profiles.validate(copy, allow_placeholders=True))

        self.assertIn("context", errors(lambda p: p["endpoints"][0].update(context=32768)))
        self.assertIn("output", errors(lambda p: p["endpoints"][0].update(output=4096)))
        self.assertEqual(errors(lambda p: p["endpoints"][0].update(thinking_budget=0)), "")
        self.assertEqual(errors(lambda p: p["endpoints"][0].update(thinking_budget=2048)), "")
        self.assertIn("thinking_budget", errors(lambda p: p["endpoints"][1].update(thinking_budget=-1)))
        self.assertIn("thinking_budget", errors(lambda p: p["endpoints"][1].update(thinking_budget=32768)))
        self.assertEqual(errors(lambda p: p["endpoints"][0].update(reasoning_effort="none")), "")
        self.assertEqual(errors(lambda p: p["endpoints"][0].update(reasoning_effort=15)), "")
        self.assertIn("reasoning_effort", errors(lambda p: p["endpoints"][0].update(reasoning_effort=0)))
        self.assertIn("reasoning_effort", errors(lambda p: p["endpoints"][0].update(reasoning_effort=101)))
        self.assertIn("reasoning_effort", errors(lambda p: p["endpoints"][0].update(reasoning_effort=4096)))
        self.assertIn("reasoning_effort", errors(lambda p: p["endpoints"][0].update(reasoning_effort="ultra")))
        self.assertIn("different ports", errors(lambda p: p["endpoints"][1].update(base_url="http://127.0.0.1:8080")))
        self.assertIn("ST_CONTEXT", errors(lambda p: p["steps"][0]["env"].update(ST_CONTEXT="1")))
        self.assertIn("ST_REASONING_EFFORT", errors(lambda p: p["steps"][0]["env"].update(ST_REASONING_EFFORT="low")))
        self.assertIn("one endpoint per role", errors(lambda p: p["endpoints"].pop()))
        self.assertIn("waits on port", errors(lambda p: p["steps"][0].update(wait_port=9000)))

    def test_compare_reports_mismatch_and_unverified(self):
        endpoint = {"model_id": "m", "context": 131072, "vision": False}

        def states(entry):
            return [row[1] for row in profiles.compare(endpoint, [entry])]

        self.assertEqual(states({"id": "m", "meta": {"n_ctx": 131072}, "architecture": {"input_modalities": ["text"]}}),
                         ["OK", "OK", "OK"])
        self.assertEqual(states({"id": "m"}), ["OK", "Unverified", "Unverified"])
        self.assertEqual(states({"id": "m", "context_length": 8192, "input_modalities": ["text", "image"]}),
                         ["OK", "Mismatch", "Mismatch"])
        self.assertEqual(states({"id": "other"}), ["Mismatch"])

    def test_verify_command_against_a_fake_server(self):
        data = built([BOX_3060], "polystrata-qwen4")
        secret = "k" * 24

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.headers.get("Authorization") != "Bearer " + secret:
                    self.send_response(401)
                    self.end_headers()
                    return
                body = json.dumps({"data": [{"id": "qwen4-35b-a3b", "meta": {"n_ctx": 131072},
                                             "architecture": {"input_modalities": ["text"]}}]}).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as folder:
                path, key_file = pathlib.Path(folder, "profile.toml"), pathlib.Path(folder, "api.key")
                key_file.write_text(secret + "\n", encoding="utf-8")
                only_profile(data)["endpoints"][0]["base_url"] = f"http://127.0.0.1:{server.server_port}"
                only_profile(data)["steps"][0]["wait_port"] = server.server_port
                only_profile(data)["steps"][0]["env"]["API_KEY_FILE"] = str(key_file)
                env = {k: v for k, v in clean_env().items() if not k.endswith("_API_KEY")}
                for context, code in ((131072, 0), (262144, 1)):
                    only_profile(data)["endpoints"][0]["context"] = context
                    path.write_text(profiles.dumps(data), encoding="utf-8")
                    run = subprocess.run([sys.executable, str(ROOT / "agent/profiles.py"), "verify", str(path)],
                                         env=env, capture_output=True, text=True, timeout=60)
                    self.assertEqual(run.returncode, code, run.stdout + run.stderr)
                self.assertIn("context Mismatch", run.stdout)
        finally:
            server.shutdown()
            server.server_close()


class TestLaunchers(unittest.TestCase):
    """Run the real launchers against stub engines, with the env exactly as the loader injects it."""

    def setUp(self):
        self.bash = find_bash()
        if not self.bash:
            self.skipTest("bash not available")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = pathlib.Path(temp.name)

    def file(self, name: str, text: str = "x") -> str:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        path.chmod(0o755)
        return path.as_posix()

    def stub(self, name: str) -> str:
        """Prints its arguments, then the server key it inherited from the environment."""
        return self.file(name, "#!/usr/bin/env bash\nprintf 'ARG %s\\n' \"$@\"\n"
                               "printf 'KEY %s\\n' \"${LLAMA_API_KEY:-}\"\n")

    def env_of(self, probes, plan_id: str, step: int = 0) -> dict:
        return profiles.step_env(only_profile(built(probes, plan_id)), step)

    def launch(self, script: str, env: dict):
        return subprocess.run([self.bash, (ROOT / script).as_posix()], env={**clean_env(), **env},
                              capture_output=True, text=True, encoding="utf-8", timeout=120)

    def args_of(self, script: str, env: dict, tag: str = "ARG") -> list[str]:
        run = self.launch(script, env)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return [line[len(tag) + 1:] for line in run.stdout.splitlines() if line.startswith(tag + " ")]

    def check(self, args: list[str], expected: dict):
        for flag, value in expected.items():
            self.assertIn(flag, args)
            self.assertEqual(args[args.index(flag) + 1], value, flag)

    def test_basalt(self):
        self.stub("basalt/bin/basalt")
        env = {**self.env_of([BOX_5070], "basalt-qwen4"), "BASALT_HOME": (self.dir / "basalt").as_posix(),
               "MODEL_PATH": self.file("m.basalt")}
        script = "recipes/basalt/scripts/run_basalt.sh"
        args = self.args_of(script, env)
        self.check(args, {
            "--alias": "qwen4-35b-a3b", "--host": "127.0.0.1", "--port": "8080", "--max-context": "131072",
            "--kv": "nvfp4", "--vram-reserve-mib": "544"})
        # Non-Maya engines keep free thinking: never inject thinking truncation.
        self.assertNotIn("--reasoning-budget-tokens", args)
        self.assertIn("--media-cache", self.args_of(script, {**env, "BASALT_MEDIA_CACHE": "on"}))
        lan = {**env, "BIND_HOST": "0.0.0.0"}
        refused = self.launch(script, lan)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("API_KEY_FILE", refused.stderr)
        self.assertNotEqual(self.launch(script, {**lan, "API_KEY_FILE": self.file("weak.key", "short\n")}).returncode, 0)
        key = self.file("api.key", "a" * 24 + "\n")
        args = self.args_of(script, {**lan, "API_KEY_FILE": key})
        self.check(args, {"--host": "0.0.0.0", "--api-key-file": key})
        self.assertNotIn("a" * 24, " ".join(args))

    def test_strata_renders_a_copy(self):
        self.file("poly/terminal/serve/server.py", "import os, sys\nfor a in sys.argv[1:]: print('ARG', a)\n"
                                                  "print('KEY', os.environ.get('STRATA_API_KEY', ''))\n")
        base_text = json.dumps({"exe": "e", "args": ["--model", "m", "--max-context", "4096", "--kv", "f16"],
                                "reasoning_budget_tokens": 2048})
        base = pathlib.Path(self.file("poly/terminal/strata-q.json", base_text))
        env = {**self.env_of([BOX_3060], "polystrata-qwen4"), "STRATA_HOME": (self.dir / "poly").as_posix(),
               "PYTHON_BIN": pathlib.Path(sys.executable).as_posix()}
        args = self.args_of("recipes/strata/scripts/run_strata.sh", env)
        self.check(args, {"--engine": "strata", "--host": "127.0.0.1", "--port": "8080", "--idle-unload": "0"})
        rendered = json.loads(base.with_name("strata-q.st.json").read_text(encoding="utf-8"))
        self.assertEqual(rendered["args"], ["--model", "m", "--max-context", "131072", "--kv", "q8_0",
                                            "--vram-reserve-mib", "768"])
        self.assertEqual(rendered["model_name"], "qwen4-35b-a3b")
        # Non-Maya engines keep free thinking: never inject reasoning_budget_tokens.
        self.assertNotIn("reasoning_budget_tokens", rendered)
        shared = json.loads(base.with_name("strata-q.st.shared-settings.json").read_text(encoding="utf-8"))
        self.assertEqual(shared["max_tokens"], 16384)
        self.assertEqual(base.read_text(encoding="utf-8"), base_text)
        script = "recipes/strata/scripts/run_strata.sh"
        lan = {**env, "BIND_HOST": "0.0.0.0"}
        self.assertIn("STRATA_API_KEY", self.launch(script, lan).stderr)
        keyed = {**lan, "API_KEY_FILE": self.file("api.key", "a" * 24 + "\r\n")}
        self.assertEqual(self.args_of(script, keyed, "KEY"), ["a" * 24])
        self.assertNotIn("a" * 24, " ".join(self.args_of(script, keyed)))

    def test_llamacpp_front_and_back(self):
        pair = [BOX_5070, BACK_3060]
        self.stub("llama/build/bin/llama-server")
        self.stub("llama/build/bin/ggml-rpc-server")
        home = (self.dir / "llama").as_posix()
        front = {**self.env_of(pair, "llamacpp-rpc-muse", 1), "LLAMA_HOME": home, "MODEL_PATH": self.file("m.gguf"),
                 "LLAMA_RPC": "192.0.2.2:50052"}
        front_script = "recipes/strata/rpc-llamacpp/scripts/run_llama_front.sh"
        args = self.args_of(front_script, front)
        self.check(args, {
            "--alias": "muse-glimmer-1.5-30b", "-c": "65536", "-n": "16384",
            "--rpc": "192.0.2.2:50052", "-ctk": "q8_0", "--port": "8080", "-np": "1"})
        # Non-Maya engines keep free thinking: never inject --reasoning-budget.
        self.assertNotIn("--reasoning-budget", args)
        draft_args = self.args_of(front_script, {**front, "LLAMA_DRAFT_MAX": "8", "LLAMA_DEVICE_DRAFT": "CUDA0"})
        self.check(draft_args, {"--draft-max": "8", "--device-draft": "CUDA0"})
        lan = {**front, "BIND_HOST": "0.0.0.0"}
        self.assertIn("LLAMA_API_KEY", self.launch(front_script, lan).stderr)
        keyed = {**lan, "API_KEY_FILE": self.file("api.key", "b" * 24 + "\n")}
        self.assertEqual(self.args_of(front_script, keyed, "KEY"), ["b" * 24])
        script = "recipes/strata/rpc-llamacpp/scripts/run_rpc_back.sh"
        back = {**self.env_of(pair, "llamacpp-rpc-muse", 0), "LLAMA_HOME": home, "RPC_BIND": "192.0.2.2"}
        self.check(self.args_of(script, back), {"-H": "192.0.2.2", "-p": "50052"})
        self.assertNotEqual(self.launch(script, {**back, "RPC_BIND": "0.0.0.0"}).returncode, 0)

    def test_mayaengine(self):
        maya_home = self.dir / "maya2-src"
        self.file("maya2-src/maya.sh",
                  "#!/usr/bin/env bash\nprintf 'ARG %s\\n' \"$@\"\n"
                  "printf 'AMBIENT_DATA_DIR=%s\\n' \"${MAYA_DATA_DIR:-UNSET}\"\n")
        core_bin = self.stub("maya2-src/build/maya-core")
        env = {**self.env_of([BOX_5070], "maya2-mistral5-s"), "MAYA_HOME": maya_home.as_posix(),
               "MAYA_DATA_DIR": (self.dir / "data").as_posix(), "MODEL_PATH": self.file("m.gguf"),
               "PYTHON_BIN": pathlib.Path(sys.executable).as_posix()}
        script = "recipes/maya-v2-single/scripts/run_maya_serve.sh"
        run = self.launch(script, env)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        # v2.0.4 guard_isolated_dev_root requires MAYA_DATA_DIR unset when using --allow-dev-binary.
        self.assertIn("AMBIENT_DATA_DIR=UNSET", run.stdout)
        args = [line[4:] for line in run.stdout.splitlines() if line.startswith("ARG ")]
        self.check(args, {"--model": "nemochonk", "--max-context": "65536", "--port": "8080",
                          "--drafting": "off", "--core-bin": core_bin})
        self.assertIn("--allow-dev-binary", args)
        self.assertNotIn("--kv", args)
        self.assertNotIn("--config", args)
        settings_path = self.dir / "data/config/server_settings.json"
        self.assertEqual(json.loads(settings_path.read_text(encoding="utf-8"))["thinking_budget"], 4096)
        # THINKING_BUDGET=0 disables server-side truncation; THINKING_BUDGET=2048 overrides default when ST_* unset.
        no_st = {k: v for k, v in env.items() if k != "ST_THINKING_BUDGET"}
        self.args_of(script, {**no_st, "THINKING_BUDGET": "0"})
        self.assertEqual(json.loads(settings_path.read_text(encoding="utf-8"))["thinking_budget"], 0)
        self.args_of(script, {**no_st, "THINKING_BUDGET": "2048"})
        self.assertEqual(json.loads(settings_path.read_text(encoding="utf-8"))["thinking_budget"], 2048)
        self.assertNotEqual(self.launch(script, {**no_st, "THINKING_BUDGET": "-1"}).returncode, 0)
        self.check(self.args_of(script, {**env, "MAYA_KV": "q8"}), {"--kv": "q8"})
        lan = {**env, "BIND_HOST": "0.0.0.0"}
        self.assertIn("MAYA_API_KEY", self.launch(script, lan).stderr)
        args = self.args_of(script, {**lan, "API_KEY_FILE": self.file("api.key", "c" * 24 + "\n")})
        self.assertNotIn("c" * 24, " ".join(args))
        config = pathlib.Path(args[args.index("--config") + 1])
        self.assertEqual(json.loads(config.read_text(encoding="utf-8")),
                         {"model_id": "nemochonk", "settings": {"api_key": "c" * 24}})
        if os.name != "nt":
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)

    def ds4_env(self, step: int) -> dict:
        self.file("fake/systemctl", "#!/usr/bin/env bash\necho inactive\n")
        return {**self.env_of([BOX_5070, BACK_3060], "maya-ds4-dual", step),
                "PATH": str(self.dir / "fake") + os.pathsep + os.environ["PATH"],
                "MAYA_ROOT": (self.dir / "maya").as_posix(), "MAYA_DS4_BIN": self.stub("maya-ds4"),
                "MAYA_POOL_BIND": "192.0.2.2", "MAYA_POOL_PEER": "192.0.2.1", "MAYA_BACK_IP": "192.0.2.2"}

    def test_ds4_back_takes_the_profile_over_config_env(self):
        self.file("pack/ds4.txt")
        env = {**self.ds4_env(0), "DS4_PACK": (self.dir / "pack").as_posix(), "MAYA_MAX_CONTEXT": "999999"}
        self.check(self.args_of("recipes/maya-v1.2.48-ds4/scripts/run_ds4_back.sh", env),
                   {"--max-context": "131072", "--ssd-cache": "22", "--part-from": "25", "--part-serve": "19090"})

    def test_ds4_front_applies_context_output_and_budget(self):
        self.file("models/maya-ds4/ds4.txt")
        (self.dir / "maya").mkdir()
        real = pathlib.Path(sys.executable).as_posix()
        python = self.file("python", "#!/usr/bin/env bash\ncase \"$1\" in\n  -c) exit 0 ;;\n"
                           "  -u) printf 'ARG %s\\n' \"$@\" ;;\n  *) exec \"" + real + "\" \"$@\" ;;\nesac\n")
        env = {**self.ds4_env(1), "MODEL_DIR": (self.dir / "models").as_posix(), "PYTHON_BIN": python}
        script = "recipes/maya-v1.2.48-ds4/scripts/run_ds4_front_serve.sh"
        self.check(self.args_of(script, env), {"--host": "127.0.0.1", "--port": "8080"})
        config = json.loads((self.dir / "maya/ds4_front.json").read_text(encoding="utf-8"))
        self.check(config["args"], {"--max-context": "131072", "--ssd-cache": "44"})
        self.assertEqual((config["model_name"], config["thinking_budget"]), ("ds4-1214-maya-xs", 4096))
        self.assertNotIn("reasoning_effort", config)
        shared = json.loads((self.dir / "maya/ds4_front.shared-settings.json").read_text(encoding="utf-8"))
        self.assertEqual(shared["max_tokens"], 16384)
        self.assertIn("pictures are not read", self.launch(script, {**env, "ST_VISION": "on"}).stderr)
        lan = {**env, "BIND_HOST": "0.0.0.0"}
        self.assertIn("MAYA_API_KEY", self.launch(script, lan).stderr)
        keyed = {**lan, "API_KEY_FILE": self.file("api.key", "d" * 24 + "\n")}
        self.check(self.args_of(script, keyed), {"--host": "0.0.0.0"})

    def test_ds4_front_thinking_budget_and_reasoning_effort(self):
        self.file("models/maya-ds4/ds4.txt")
        (self.dir / "maya").mkdir()
        real = pathlib.Path(sys.executable).as_posix()
        python = self.file("python", "#!/usr/bin/env bash\ncase \"$1\" in\n  -c) exit 0 ;;\n"
                           "  -u) printf 'ARG %s\\n' \"$@\" ;;\n  *) exec \"" + real + "\" \"$@\" ;;\nesac\n")
        base = {k: v for k, v in self.ds4_env(1).items() if k not in ("ST_THINKING_BUDGET", "ST_REASONING_EFFORT")}
        base.update(MODEL_DIR=(self.dir / "models").as_posix(), PYTHON_BIN=python)
        script = "recipes/maya-v1.2.48-ds4/scripts/run_ds4_front_serve.sh"
        cfg_path = self.dir / "maya/ds4_front.json"

        # Case 1: THINKING_BUDGET=2048 + REASONING_EFFORT=15 (written as JSON integers).
        self.args_of(script, {**base, "THINKING_BUDGET": "2048", "REASONING_EFFORT": "15"})
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertIs(type(cfg["thinking_budget"]), int)
        self.assertEqual(cfg["thinking_budget"], 2048)
        self.assertIs(type(cfg["reasoning_effort"]), int)
        self.assertEqual(cfg["reasoning_effort"], 15)

        # Case 2: REASONING_EFFORT=none (written as JSON string).
        self.args_of(script, {**base, "REASONING_EFFORT": "none"})
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertIs(type(cfg["reasoning_effort"]), str)
        self.assertEqual(cfg["reasoning_effort"], "none")
        self.assertEqual(cfg["thinking_budget"], 4096)

        # Case 3: THINKING_BUDGET=0 (and empty string) explicitly writes 0 (uncapped in v1.2.48).
        for zero in ("0", ""):
            self.args_of(script, {**base, "THINKING_BUDGET": zero})
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(cfg["thinking_budget"], 0)
            self.assertNotIn("reasoning_effort", cfg)

        # Case 4: Invalid values rejected before launch.
        for bad_effort in ("4096", "0", "101", "ultra", "-5"):
            run = self.launch(script, {**base, "REASONING_EFFORT": bad_effort})
            self.assertNotEqual(run.returncode, 0, bad_effort)
            self.assertIn("REASONING_EFFORT", run.stderr, bad_effort)
        bad_budget = self.launch(script, {**base, "THINKING_BUDGET": "-10"})
        self.assertNotEqual(bad_budget.returncode, 0)
        self.assertIn("THINKING_BUDGET", bad_budget.stderr)

        # Profile-injected ST_* values override shell THINKING_BUDGET / REASONING_EFFORT.
        self.args_of(script, {**base, "THINKING_BUDGET": "2048", "ST_THINKING_BUDGET": "8192",
                              "REASONING_EFFORT": "15", "ST_REASONING_EFFORT": "high"})
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual((cfg["thinking_budget"], cfg["reasoning_effort"]), (8192, "high"))

        # Decoupled runtime dir + custom DS4_PACK keep MAYA_ROOT untouched.
        rt_dir = self.dir / "runtime-ds4"
        alt_pack = self.dir / "runtime-ds4/maya-ds4"
        self.file("runtime-ds4/maya-ds4/ds4.txt")
        self.args_of(script, {**base, "MAYA_RUNTIME_DIR": rt_dir.as_posix(), "DS4_PACK": alt_pack.as_posix()})
        rt_cfg = json.loads((rt_dir / "ds4_front.json").read_text(encoding="utf-8"))
        self.check(rt_cfg["args"], {"--pack": alt_pack.as_posix()})
        self.assertEqual(rt_cfg["tokenizer"], alt_pack.as_posix() + "/tokenizer")

    def from_config(self, recipe: str, script: str, overrides: dict, injected: dict) -> list[str]:
        """Source config.example.env, point it at stubs, then launch as a manual start would."""
        local = self.file("overrides.env", "".join(f"{k}='{v}'\n" for k, v in overrides.items()))
        run = subprocess.run([self.bash, "-c", 'set -a; . "$1"; . "$2"; set +a; exec bash "$3"', "bash",
                              (ROOT / recipe / "config.example.env").as_posix(), local, (ROOT / recipe / script).as_posix()],
                             env={**clean_env(), **injected}, capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return [line[4:] for line in run.stdout.splitlines() if line.startswith("ARG ")]

    def test_config_env_starts_conservative_and_injected_values_win(self):
        self.stub("basalt/bin/basalt")
        basalt = {"BASALT_HOME": (self.dir / "basalt").as_posix(), "MODEL_PATH": self.file("m.basalt")}
        self.check(self.from_config("recipes/basalt", "scripts/run_basalt.sh", basalt, {}),
                   {"--max-context": "131072", "--kv": "nvfp4", "--host": "127.0.0.1"})
        self.check(self.from_config("recipes/basalt", "scripts/run_basalt.sh", basalt, {"ST_CONTEXT": "65536"}),
                   {"--max-context": "65536"})

        self.file("poly/terminal/serve/server.py", "import sys\nfor a in sys.argv[1:]: print('ARG', a)\n")
        base = pathlib.Path(self.file("poly/terminal/strata-q.json", json.dumps({"args": ["--max-context", "1"]})))
        strata = {"STRATA_HOME": (self.dir / "poly").as_posix(), "PYTHON_BIN": pathlib.Path(sys.executable).as_posix()}
        self.from_config("recipes/strata", "scripts/run_strata.sh", strata, {"ST_CONTEXT": "262144"})
        rendered = json.loads(base.with_name("strata-q.st.json").read_text(encoding="utf-8"))
        self.assertEqual(rendered["args"], ["--max-context", "262144", "--kv", "q8_0", "--vram-reserve-mib", "768"])
        self.assertEqual(rendered["model_name"], "qwen4-35b-a3b")

        self.stub("llama/build/bin/llama-server")
        self.stub("llama/build/bin/ggml-rpc-server")
        llama = {"LLAMA_HOME": (self.dir / "llama").as_posix(), "MODEL_PATH": self.file("m.gguf")}
        llama_args = self.from_config("recipes/strata/rpc-llamacpp", "scripts/run_llama_front.sh", llama, {})
        self.check(llama_args, {"-c": "65536", "-n": "16384", "--rpc": "192.0.2.2:50052", "-ctk": "q8_0"})
        self.assertNotIn("--reasoning-budget", llama_args)
        self.check(self.from_config("recipes/strata/rpc-llamacpp", "scripts/run_rpc_back.sh", llama, {}),
                   {"-H": "192.0.2.2", "-p": "50052"})

        self.stub("maya2-cfg/maya.sh")
        self.stub("maya2-cfg/build/maya-core")
        maya = {"MAYA_HOME": (self.dir / "maya2-cfg").as_posix(),
                "MAYA_DATA_DIR": (self.dir / "maya2-data").as_posix(),
                "MODEL_PATH": self.file("m2.gguf"), "PYTHON_BIN": pathlib.Path(sys.executable).as_posix()}
        self.check(self.from_config("recipes/maya-v2-single", "scripts/run_maya_serve.sh", maya,
                                    {"ST_CONTEXT": "131072", "ST_THINKING_BUDGET": "0"}),
                   {"--model": "nemochonk", "--max-context": "131072", "--host": "127.0.0.1"})
        saved = json.loads((self.dir / "maya2-data/config/server_settings.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["thinking_budget"], 0)


class TestStage(unittest.TestCase):
    def test_download_verifies_resumes_and_never_overwrites(self):
        digest = hashlib.sha256(b"abc").hexdigest()

        class Reply(io.BytesIO):
            status = 206

        with tempfile.TemporaryDirectory() as folder:
            done = pathlib.Path(folder, "done")
            done.write_bytes(b"abc")
            self.assertEqual(stage.download("https://invalid.example/w", done, digest), "already verified")
            with self.assertRaisesRegex(RuntimeError, "different SHA-256"):
                stage.download("https://invalid.example/w", done, "0" * 64)
            self.assertEqual(done.read_bytes(), b"abc")
            with self.assertRaisesRegex(RuntimeError, "non-HTTPS"):
                stage.download("http://invalid.example/w", pathlib.Path(folder, "plain"), digest)
            target = pathlib.Path(folder, "big")
            pathlib.Path(folder, "big.part").write_bytes(b"ab")
            with mock.patch("urllib.request.urlopen", return_value=Reply(b"c")) as opened:
                self.assertEqual(stage.download("https://invalid.example/w", target, digest), "downloaded")
            self.assertEqual(opened.call_args[0][0].get_header("Range"), "bytes=2-")
            self.assertEqual(target.read_bytes(), b"abc")
            with mock.patch("urllib.request.urlopen", return_value=Reply(b"zzz")):
                with self.assertRaisesRegex(RuntimeError, "mismatch"):
                    stage.download("https://invalid.example/w", pathlib.Path(folder, "bad"), digest)
            self.assertFalse(pathlib.Path(folder, "bad").exists() or pathlib.Path(folder, "bad.part").exists())

    def test_unpack_makes_a_new_folder_and_blocks_traversal(self):
        def archive(path, name):
            with tarfile.open(path, "w:gz") as handle:
                info = tarfile.TarInfo(name)
                info.size = 1
                handle.addfile(info, io.BytesIO(b"x"))

        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            archive(root / "ok.tar.gz", "top/pyproject.toml")
            self.assertEqual(stage.unpack(root / "ok.tar.gz", root / "engine"), "unpacked")
            self.assertTrue((root / "engine/pyproject.toml").is_file())
            self.assertEqual(stage.unpack(root / "ok.tar.gz", root / "engine"), "already unpacked")
            archive(root / "evil.tar.gz", "../outside")
            with self.assertRaises(tarfile.TarError):
                stage.unpack(root / "evil.tar.gz", root / "other")
            self.assertFalse((root.parent / "outside").exists())

    def test_dry_run_lists_pinned_urls(self):
        run = subprocess.run([sys.executable, str(ROOT / "agent/stage.py"), "basalt-qwen4", "--dry-run"],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("/releases/download/v0.12.0/", run.stdout)
        self.assertIn("/resolve/e986e975935d96b01f491dd9f9bf4ca9dce112d5/", run.stdout)
        maya = subprocess.run([sys.executable, str(ROOT / "agent/stage.py"), "maya2-mistral5-s", "--dry-run"],
                              capture_output=True, text=True, timeout=60)
        self.assertIn("NemoChonk-Nano-95B-A7B-Preview-Maya-S-IQ2_M.gguf", maya.stdout)
        unknown = subprocess.run([sys.executable, str(ROOT / "agent/stage.py"), "nope", "--dry-run"],
                                 capture_output=True, text=True, timeout=60)
        self.assertNotEqual(unknown.returncode, 0)


if __name__ == "__main__":
    unittest.main()
