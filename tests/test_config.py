from pathlib import Path
from unittest.mock import patch
import os
import tempfile
import textwrap
import unittest

from salamanda.cli import _parser
from salamanda.config import load_config


class ConfigTests(unittest.TestCase):
    def test_runtime_profile_paths_resolve_relative_to_config(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.toml"
            cfg_path.write_text(
                textwrap.dedent(
                    """\
                    [execution]
                    backend = "direct"

                    [execution.resource_groups]
                    default = 2
                    cpu-heavy = 1

                    [profiles.default]
                    path_prepend = ["venv/bin"]
                    env_file = "secrets/runtime.env"
                    environment = { MODE = "test" }

                    [[repos]]
                    id = "demo"
                    url = "unused"
                    """
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.execution.backend, "direct")
            self.assertEqual(cfg.execution.limit_for("cpu-heavy"), 1)
            profile = cfg.profile("default")
            self.assertEqual(
                profile.path_prepend,
                (str((root / "venv/bin").resolve()),),
            )
            self.assertEqual(
                profile.env_file,
                (root / "secrets/runtime.env").resolve(),
            )
            self.assertEqual(dict(profile.environment), {"MODE": "test"})

    def test_dashboard_default_port_is_8770(self):
        with patch.dict(os.environ, {}, clear=True):
            args = _parser().parse_args(["web"])
        self.assertEqual(args.port, 8770)


if __name__ == "__main__":
    unittest.main()
