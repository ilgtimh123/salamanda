from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class MultiNodeInstallSurfaceTests(unittest.TestCase):
    def test_linux_controller_persists_remote_token_outside_repo(self):
        installer = (ROOT / "scripts" / "install_systemd.sh").read_text(encoding="utf-8")
        unit = (ROOT / "systemd" / "salamanda.service").read_text(encoding="utf-8")
        self.assertIn("SALAMANDA_ENV_FILE", installer)
        self.assertIn("chmod 600", installer)
        self.assertIn("token_env", installer)
        self.assertIn("CHANGE_ME_ENV_FILE", unit)
        self.assertIn("EnvironmentFile=-CHANGE_ME_ENV_FILE", unit)
        self.assertNotIn("SALAMANDA_NODE_TOKEN=", unit)

    def test_linux_installer_has_valid_bash_syntax(self):
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("bash is unavailable")
        proc = subprocess.run(
            [bash, "-n", str(ROOT / "scripts" / "install_systemd.sh")],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_windows_installer_runs_end_to_end_acceptance_by_default(self):
        installer = (ROOT / "scripts" / "install_windows_node.ps1").read_text(encoding="utf-8")
        runner = (ROOT / "scripts" / "run_windows_node.ps1").read_text(encoding="utf-8")
        self.assertIn("nodes-acceptance", installer)
        self.assertIn("Acceptance PASS", installer)
        self.assertIn("SkipAcceptance", installer)
        self.assertIn("token_env", installer)
        self.assertIn('SetEnvironmentVariable($TokenEnvName, $NodeToken, "User")', installer)
        self.assertIn("run_windows_node.ps1", installer)
        self.assertIn('GetEnvironmentVariable($TokenEnvName, "User")', runner)
        self.assertIn('SetEnvironmentVariable($TokenEnvName, $Token, "Process")', runner)
        self.assertNotIn("SALAMANDA_NODE_TOKEN is not set", installer)
        self.assertNotIn("api.openai.com", installer.lower())
        self.assertNotIn("chatgpt.com", installer.lower())
        self.assertNotIn("api.openai.com", runner.lower())
        self.assertNotIn("chatgpt.com", runner.lower())


if __name__ == "__main__":
    unittest.main()
