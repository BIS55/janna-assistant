"""Exercise the real deployment shell with fake SSH/rsync, never a VPS."""

import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/scripts/deploy.sh"

FAKE = '''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import stat
import sys
command = Path(sys.argv[0]).name
record = {"command": command, "args": sys.argv[1:]}
assert "VPS_SSH_KEY" not in os.environ
assert "VPS_KNOWN_HOSTS" not in os.environ
if command == "ssh":
    config = Path(sys.argv[2])
    directory = config.parent
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE((directory / "key").stat().st_mode) == 0o600
    assert stat.S_IMODE((directory / "known_hosts").stat().st_mode) == 0o600
    assert (directory / "key").read_text().strip()
    assert (directory / "known_hosts").read_text().strip()
    assert "StrictHostKeyChecking yes" in config.read_text()
    assert "BatchMode yes" in config.read_text()
    record["directory"] = str(directory)
with open(os.environ["DEPLOY_TEST_LOG"], "a") as output:
    output.write(json.dumps(record) + "\\n")
stage = command
if command == "ssh":
    stage = "preflight" if "test -d" in sys.argv[-1] else "deploy"
if os.environ.get("DEPLOY_TEST_FAIL") == stage:
    sys.exit(23)
'''


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.log = self.root / "calls.jsonl"
        for command in ("ssh", "rsync"):
            path = self.root / command
            path.write_text(FAKE)
            path.chmod(0o755)
        self.key = secrets.token_hex(32)  # Opaque test material, not an SSH key.
        self.env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}",
                        VPS_HOST="vps.example.invalid", VPS_USER="deploy",
                        VPS_SSH_KEY=self.key, VPS_KNOWN_HOSTS="public-host-key-test-data",
                        DEPLOY_TEST_LOG=str(self.log))
        self.env.pop("DEPLOY_TEST_FAIL", None)

    def run_script(self):
        result = subprocess.run(["bash", str(SCRIPT)], cwd=ROOT, env=self.env,
                                capture_output=True, text=True)
        self.assertNotIn(self.key, result.stdout + result.stderr)
        self.assertNotIn(self.env.get("VPS_KNOWN_HOSTS", "no-value"), result.stdout + result.stderr)
        self.calls = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        for call in self.calls:
            if "directory" in call:
                self.assertFalse(Path(call["directory"]).exists(), "temporary SSH files not removed")
        return result

    def test_success_syncs_only_after_preflight_and_restarts(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call["command"] for call in self.calls], ["ssh", "rsync", "ssh"])
        sync = self.calls[1]["args"]
        self.assertEqual(sync[-2:], ["./", "production:/opt/janna-assistant/"])
        for pattern in (".env", ".env.*", "data", ".git"):
            self.assertIn(f"--exclude={pattern}", sync)
        self.assertFalse(any(arg.startswith("--delete") for arg in sync))
        self.assertNotIn("--remove-source-files", sync)
        self.assertEqual(self.calls[-1]["args"][-1],
                         "set -eu; cd /opt/janna-assistant; docker compose up -d --build --remove-orphans; docker compose ps")

    def test_missing_secret_fails_before_any_connection(self):
        del self.env["VPS_SSH_KEY"]
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls, [])

    def test_missing_trusted_host_key_fails_before_any_connection(self):
        del self.env["VPS_KNOWN_HOSTS"]
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls, [])

    def test_invalid_host_does_not_inject_ssh_config(self):
        self.env["VPS_HOST"] = "host\nProxyCommand malicious"
        self.assertNotEqual(self.run_script().returncode, 0)
        self.assertEqual(self.calls, [])

    def test_invalid_user_does_not_inject_ssh_config(self):
        self.env["VPS_USER"] = "user\nStrictHostKeyChecking no"
        self.assertNotEqual(self.run_script().returncode, 0)
        self.assertEqual(self.calls, [])

    def test_preflight_failure_stops_before_rsync(self):
        self.env["DEPLOY_TEST_FAIL"] = "preflight"
        self.assertEqual(self.run_script().returncode, 23)
        self.assertEqual([call["command"] for call in self.calls], ["ssh"])

    def test_rsync_failure_prevents_restart_and_propagates(self):
        self.env["DEPLOY_TEST_FAIL"] = "rsync"
        self.assertEqual(self.run_script().returncode, 23)
        self.assertEqual([call["command"] for call in self.calls], ["ssh", "rsync"])

    def test_remote_deploy_failure_propagates(self):
        self.env["DEPLOY_TEST_FAIL"] = "deploy"
        self.assertEqual(self.run_script().returncode, 23)
        self.assertEqual(len(self.calls), 3)

    def test_workflow_gate_depends_on_successful_tests(self):
        workflow = (ROOT / ".github/workflows/tests.yml").read_text()
        job = workflow.split("\n  deploy:\n", 1)[1]
        self.assertIn("    needs: tests\n", job)
        self.assertIn("    if: github.event_name == 'push' && github.ref == 'refs/heads/main'\n", job)
        self.assertIn("      cancel-in-progress: false\n", job)
        self.assertNotIn("continue-on-error", workflow)
        self.assertNotIn("always()", job)
        for name in ("VPS_HOST", "VPS_USER", "VPS_SSH_KEY"):
            self.assertIn("${{ secrets." + name + " }}", job)


if __name__ == "__main__":
    unittest.main()
