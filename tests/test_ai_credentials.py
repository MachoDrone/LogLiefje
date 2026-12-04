"""Offline checks for the AI launcher's credential boundary and report flow."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
GITHUB_ENV = {"GITHUB_TOKEN", "GH_TOKEN", "_GT_A", "_GT_B", "_GT_C"}


class AICredentialsTest(unittest.TestCase):
    def launch(self, inherited=False):
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            commands = sandbox / "bin"
            commands.mkdir()
            (sandbox / "home").mkdir()
            # No real network, Docker, package manager or collector commands are
            # available to the launcher. Only inert text-processing tools remain.
            for name in "bash dirname tr date grep sed head cut tail awk".split():
                executable = shutil.which(name)
                self.assertIsNotNone(executable, f"Required test tool: {name}")
                (commands / name).symlink_to(executable)
            jq = commands / "jq"
            jq.write_text("#!/bin/bash\nexit 2\n")
            jq.chmod(0o755)

            source = (ROOT / "LogLiefje-ai.sh").read_text()
            # Permit a safe before-fix reproduction without executing or logging
            # the old embedded credential. Reject an unexpected legacy layout.
            if re.search(r"^_gta[123]=", source, re.MULTILINE):
                source, count = re.subn(
                    r"^(?:_gta[123]|GITHUB_TOKEN)=.*$",
                    lambda match: match.group().split("=", 1)[0]
                    + "='fixture-credential'",
                    source,
                    flags=re.MULTILINE,
                )
                self.assertEqual(count, 4, "Unexpected legacy credential layout")
            launcher = sandbox / "LogLiefje-ai.sh"
            launcher.write_text(source)
            (sandbox / "LogLiefje.sh").write_text(
                "#!/bin/bash\n"
                "[[ \"$1\" == --no-upload ]] || exit 2\n"
                "printf 'RAW-FIXTURE-REPORT\\n' > mylog.txt\n"
                "printf 'Collected fixture report\\n'\n"
            )
            docker = commands / "docker"
            docker.write_text(f"#!{sys.executable}\n" + '''
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
if args[:1] == ["inspect"]:
    print("0.04.2")
elif args[:2] == ["image", "inspect"]:
    pass
elif args[:1] == ["run"]:
    names = []
    volumes = []
    index = 1
    while index < len(args):
        if args[index] in ("-e", "--env"):
            index += 1
            names.append(args[index].split("=", 1)[0])
        elif args[index].startswith("--env="):
            names.append(args[index][6:].split("=", 1)[0])
        elif args[index] == "--env-file":
            # A credential-bearing env file must also fail the boundary check.
            names.append("ENV_FILE")
            index += 1
        elif args[index] == "-v":
            index += 1
            volumes.append(args[index])
        index += 1
    # Persist only names and booleans, never argument or credential values.
    Path(os.environ["DOCKER_METADATA"]).write_text(json.dumps({
        "env_names": names,
        "raw_report_mounted": any(v.endswith(":/input/mylogs.txt:ro") for v in volumes),
        "model_cache_mounted": "logliefje-model-cache:/root/.ollama" in volumes,
        "remove_container": "--rm" in args,
    }))
    print("===LOGLIEFJE_REPORT_START===")
    print("AI-FIXTURE-REPORT")
    print("===LOGLIEFJE_REPORT_END===")
else:
    sys.exit(2)
''')
            docker.chmod(0o755)
            metadata = sandbox / "docker.json"
            environment = {
                "PATH": str(commands), "HOME": str(sandbox / "home"),
                "DOCKER_METADATA": str(metadata), "LC_ALL": "C.UTF-8",
            }
            if inherited:
                environment.update({name: "fixture-inherited-value" for name in GITHUB_ENV})
            result = subprocess.run(
                [str(commands / "bash"), str(launcher), "--cpu", "--no-upload"],
                input="fixture-user\n", cwd=sandbox, env=environment,
                text=True, capture_output=True, timeout=20,
            )
            # Do not include captured launcher output in failure messages.
            self.assertEqual(result.returncode, 0, "Fixture launcher failed")
            self.assertTrue(metadata.exists(), "AI container was not launched")
            self.assertEqual((sandbox / "mylog.txt").read_text(), "RAW-FIXTURE-REPORT\n")
            self.assertTrue("AI-FIXTURE-REPORT" in result.stdout, "AI report was not displayed")
            self.assertTrue("RAW-FIXTURE-REPORT" in result.stdout, "Raw report was not displayed")
            self.assertTrue("Skipping upload (--no-upload mode)" in result.stdout)
            return json.loads(metadata.read_text())

    def test_ai_and_raw_report_flow(self):
        metadata = self.launch()
        self.assertTrue(metadata["raw_report_mounted"])
        self.assertTrue(metadata["model_cache_mounted"])
        self.assertTrue(metadata["remove_container"])
        self.assertTrue({"FORCE_CPU", "LOG_SCOPE"}.issubset(metadata["env_names"]))

    def test_no_github_credentials_reach_container(self):
        for inherited in (False, True):
            with self.subTest(inherited_credentials=inherited):
                metadata = self.launch(inherited=inherited)
                self.assertFalse((GITHUB_ENV | {"ENV_FILE"}) & set(metadata["env_names"]))

    def test_anonymous_keyword_read_and_no_token_write(self):
        spec = importlib.util.spec_from_file_location(
            "keyword_sync_fixture", ROOT / "logliefje-ai" / "keyword_sync.py"
        )
        sync = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sync)
        expected = (
            {"version": 1, "keywords": [{"pattern": "fixture error"}]},
            {"version": 1, "patterns": []},
            {"version": 1, "false_positives": []},
        )
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=True):
            target = Path(directory) / "keywords"

            def clone(args, **kwargs):
                self.assertEqual(args, [
                    "clone", "--depth", "1",
                    "https://github.com/MachoDrone/logliefje-keywords.git", str(target),
                ])
                target.mkdir()
                for name, contents in zip(
                    ("keywords.json", "patterns.json", "false-positives.json"), expected
                ):
                    (target / name).write_text(json.dumps(contents))
                return True, ""

            with mock.patch.object(sync, "KEYWORD_DIR", str(target)), \
                    mock.patch.object(sync, "_run_git", side_effect=clone) as git:
                self.assertEqual(sync.pull_keywords(), expected)
                git.assert_called_once()
                git.reset_mock()
                with contextlib.redirect_stdout(io.StringIO()), \
                        mock.patch.object(sync.time, "sleep") as sleep:
                    self.assertFalse(sync.push_new_keywords([{"pattern": "new fixture error"}]))
                git.assert_not_called()
                sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
