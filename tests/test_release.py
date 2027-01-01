import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
RECIPE = ROOT / "recipes" / "maya-v1.2.48-ds4"
# Documentation ranges (192.0.2.0/24), loopback and the wildcard are the only addresses allowed.
ALLOWED_IP = re.compile(r"^(?:127\.|192\.0\.2\.|0\.0\.0\.0$|255\.255\.255\.255$)")
PRIVATE = {
    "private IPv4": r"\b(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2})\b",
    "personal home path": r"/home/(?!user\b)[a-z_][a-z0-9_-]+|[A-Za-z]:\\+Users\\+(?!<)\w+",
    "local mount or work path": r"/mnt/[a-z0-9]+|[A-Za-z]:\\+Work\\",
    "token or key": r"\b(?:hf_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,})|-----BEGIN [A-Z ]*PRIVATE KEY",
}


def repo_files() -> list[pathlib.Path]:
    listed = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                            cwd=ROOT, capture_output=True, check=True).stdout.decode("utf-8")
    return sorted(ROOT / name for name in listed.split("\0") if name and (ROOT / name).is_file())


def text_of(path: pathlib.Path) -> str | None:
    data = path.read_bytes()
    return None if b"\0" in data else data.decode("utf-8")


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


SCRIPTS = [p for p in repo_files() if p.suffix == ".sh"]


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

    def test_removed_tools_stay_removed(self):
        for name in ("agent", "catalog", "ecosystem.json", "fetch-companion.py"):
            self.assertFalse((ROOT / name).exists(), name)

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
            expected = "100644" if path.name == "common.sh" else "100755"
            self.assertEqual(modes.get(name), expected, name)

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
            text = path.read_text(encoding="utf-8")
            code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
            self.assertRegex(code, r"(?m)^exec ", path.name)
            self.assertNotRegex(code, r"\b(nohup|setsid|disown)\b|(?m:&\s*$)", path.name)
            if "--host " in code:
                self.assertIn('MAYA_HTTP_HOST:-127.0.0.1', code, path.name)
                self.assertRegex(code, r"require_strong_key|without MAYA_API_KEY", path.name)
        for path in repo_files():
            if path.suffix in (".toml", ".env", ".md"):
                self.assertNotRegex(path.read_text(encoding="utf-8"), r"MAYA_HTTP_HOST=[\"']?0\.0\.0\.0", path.name)

    def test_front_refuses_lan_without_key(self):
        bash = find_bash()
        if not bash:
            self.skipTest("bash not available")
        env = {k: v for k, v in os.environ.items() if not k.startswith("MAYA_")}
        env.update(MAYA_ROOT="/nonexistent", MODEL_DIR="/nonexistent", CUDA_ARCH="120")
        lan = {**env, "MAYA_HTTP_HOST": "0.0.0.0"}
        launcher = (RECIPE / "scripts/run_ds4_front_serve.sh").as_posix()
        cases = [(lan, "", []), (lan, "short", []), (lan, "a" * 16 + ",b", []),
                 (env, "", ["--host", "0.0.0.0"]), (env, "", ["--host=0.0.0.0"]), (env, "", ["--api-key", "x"])]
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
        names = set(re.findall(r"\$\{([A-Z0-9_]+)\}", template.read_text(encoding="utf-8")))
        launcher = (RECIPE / "scripts/run_ds4_front_serve.sh").read_text(encoding="utf-8")
        for name in names:
            self.assertRegex(launcher, rf"\b(export[^\n]*\b{name}\b|need_env[^\n]*\b{name}\b)", name)
        with tempfile.TemporaryDirectory() as folder:
            out = pathlib.Path(folder) / "front.json"
            env = {**os.environ, **{name: f'value "{name}" \\ here' for name in names}}
            command = [sys.executable, str(RECIPE / "scripts/render_config.py"), str(template), str(out)]
            subprocess.run(command, env=env, check=True)
            rendered = json.loads(out.read_text(encoding="utf-8"))
            self.assertNotIn("${", json.dumps(rendered))
            self.assertIn('value "MAYA_BACK_IP"', rendered["args"][3])
            env.pop("MAYA_BACK_IP")
            missing = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(missing.returncode, 1)
            self.assertIn("MAYA_BACK_IP", missing.stderr)

    def test_weights_and_requirements_are_pinned(self):
        lines = (RECIPE / "weights.sha256").read_text(encoding="utf-8").split("\n")
        entries = [line for line in lines if line]
        self.assertEqual(len(entries), 9)
        for line in entries:
            self.assertRegex(line, r"^[0-9a-f]{64}  (Maya-XS|dspark|vision)/[\w.\-]+$")
        pins = (RECIPE / "requirements.txt").read_text(encoding="utf-8").split()
        self.assertTrue(all(re.fullmatch(r"[a-z][a-z0-9-]*==[\d.]+", pin) for pin in pins), pins)
        self.assertTrue({"pillow==13.0.0", "numpy==2.5.3"} <= set(pins))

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


if __name__ == "__main__":
    unittest.main()
