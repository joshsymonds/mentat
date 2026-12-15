"""Source contract for the packaged LiveKit voice environment."""

import ast
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


def _local_agent_modules(agent: ast.AST, voice_dir: Path) -> set[str]:
    names = set()
    for node in ast.walk(agent):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module)
        elif isinstance(node, ast.Import):
            names.update(alias.name.split(".", 1)[0] for alias in node.names)
    return {module for module in names if (voice_dir / f"{module}.py").is_file()}


class VoiceEnvironmentSourceContractTest(unittest.TestCase):
    def test_plain_local_import_is_included_in_source_contract(self):
        with tempfile.TemporaryDirectory() as temporary:
            voice_dir = Path(temporary)
            (voice_dir / "future_local.py").write_text("VALUE = 1\n")
            agent = ast.parse("import future_local\n")
            self.assertEqual(_local_agent_modules(agent, voice_dir), {"future_local"})
    def test_every_local_agent_module_is_in_both_worker_sources(self):
        root = Path(__file__).resolve().parents[2]
        voice_dir = root / "voice"
        agent = ast.parse((voice_dir / "agent.py").read_text())
        local_modules = _local_agent_modules(agent, voice_dir)

        self.assertIn("profiles", local_modules)
        pending = list(local_modules)
        while pending:
            module = pending.pop()
            tree = ast.parse((voice_dir / f"{module}.py").read_text())
            found = _local_agent_modules(tree, voice_dir) - local_modules
            pending.extend(found)
            local_modules.update(found)

        module_paths = {f"../voice/{module}.py" for module in local_modules}
        nix_source = (root / "nix" / "module.nix").read_text()
        voice_source = nix_source.split("voiceSource =", 1)[1].split("# Keep the public front", 1)[0]
        self.assertIn("../voice/spoken-style.txt", voice_source.split())
        missing_production = module_paths - set(re.findall(r"\.\./voice/[A-Za-z0-9_]+\.py", voice_source))
        self.assertFalse(missing_production, f"production voiceSource omits {sorted(missing_production)}")

        dev_stack = ast.parse((voice_dir / "evals" / "dev_stack.py").read_text())
        voice_files = next(
            node.value
            for node in ast.walk(dev_stack)
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "voice_files" for target in node.targets)
        )
        self.assertIn("spoken-style.txt", ast.literal_eval(voice_files))
        staged_files = {name for name in ast.literal_eval(voice_files) if name.endswith(".py")}
        missing_staging = {f"{module}.py" for module in local_modules} - staged_files
        self.assertFalse(missing_staging, f"live-eval staging omits {sorted(missing_staging)}")

    def test_household_worker_modules_are_in_both_worker_sources(self):
        root = Path(__file__).resolve().parents[2]
        voice = root / "voice"
        nix = (root / "nix/module.nix").read_text().split("voiceSource =", 1)[1].split("];", 1)[0]
        production = set(re.findall(r"\.\./voice/([\w.-]+)", nix))
        tree = ast.parse((voice / "evals/dev_stack.py").read_text())
        staged = next(set(ast.literal_eval(node.value)) for node in ast.walk(tree)
                      if isinstance(node, ast.Assign)
                      and any(isinstance(t, ast.Name) and t.id == "voice_files" for t in node.targets))
        with tempfile.TemporaryDirectory() as directory:
            for name in production & staged:
                if name.endswith((".py", ".txt")):
                    shutil.copyfile(voice / name, Path(directory) / name)
            subprocess.run([sys.executable, "-I", "-c", """
import sys
sys.path.insert(0, ".")
import house_live, house_channel, house_room, house_rooms, house_contract
import house_ports, house_worker, house_speech, house_responses
assert house_channel.Dispatch is house_worker.Dispatch is house_responses.Dispatch
assert house_room.Final is house_speech.Final is house_responses.Final
assert house_rooms.Admission is house_ports.Admission is house_contract.Admission
assert house_live.Observation is house_room.Observation is house_ports.Observation
assert house_worker.household_instructions()
"""], cwd=directory, check=True)

    def test_local_turn_detector_is_pinned_and_runs_offline(self):
        source = (Path(__file__).resolve().parents[2] / "nix" / "voice-env.nix").read_text()
        local = source.split("livekit-local-inference = wheelPackage", 1)[1].split(");", 1)[0]
        self.assertIn('version = "0.3.2";', local)
        self.assertIn('hash = "sha256-', local)
        self.assertNotIn("livekit-plugins-turn-detector", source)
        self.assertNotIn("huggingface.co", source)
        check = source.split('env -i HOME="$TMPDIR/clean-home"', 1)[1]
        self.assertIn('TurnDetector(version="v1-mini")', check)
        self.assertIn('{"en", "es"} <= EOT_THRESHOLDS.keys()', check)
        self.assertIn("EOT().predict(", check)
        self.assertIn("assert 0 <= score <= 1", check)

    def test_elevenlabs_plugin_is_pinned_in_the_production_interpreter(self):
        source = (Path(__file__).resolve().parents[2] / "nix" / "voice-env.nix").read_text()

        package = re.search(
            r"livekit-plugins-elevenlabs\s*=\s*wheelPackage\s*\{(?P<body>.*?)\n  \};",
            source,
            re.DOTALL,
        )
        self.assertIsNotNone(package, "ElevenLabs plugin must be packaged as an upstream wheel")
        body = package.group("body")
        self.assertRegex(body, r'pname\s*=\s*"livekit-plugins-elevenlabs";')
        self.assertRegex(body, r'wheelName\s*=\s*"livekit_plugins_elevenlabs";')
        self.assertRegex(body, r'version\s*=\s*"1\.9\.2";')
        self.assertRegex(
            body,
            r'hash\s*=\s*"sha256-UJDO4Py1NsLIOqFtni3jTSWs3tkzoGAlG3u0jWqSP5U=";',
        )
        self.assertRegex(body, r"dependencies\s*=\s*\[\s*livekit-agents\s*\];")
        self.assertIn("pythonImportsCheck = [ \"livekit.plugins.elevenlabs\" ];", body)

        runtime = source.split("(pkgs.python3.withPackages (_: [", 1)[1].split(
            "])).overrideAttrs", 1
        )[0]
        self.assertIn("livekit-plugins-elevenlabs", runtime)
        self.assertIn("from livekit.plugins import elevenlabs, silero", source)
        self.assertIn('elevenlabs.TTS(api_key="synthetic-test-key")', source)

    def test_dtln_noise_suppression_is_absent_from_the_voice_environment(self):
        source = (Path(__file__).resolve().parents[2] / "nix" / "voice-env.nix").read_text()
        self.assertNotRegex(source, re.compile("dtln", re.IGNORECASE))


if __name__ == "__main__":
    unittest.main()
