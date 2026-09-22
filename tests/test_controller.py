from pathlib import Path
import tempfile
import textwrap
import unittest

from salamanda.config import load_config
from salamanda.controller import Controller


class ControllerTests(unittest.TestCase):
    def test_workspace_allows_only_one_controller_process(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.toml"
            cfg_path.write_text(
                textwrap.dedent(
                    f"""\
                    [controller]
                    workspace_root = "{root / 'workspace'}"

                    [[repos]]
                    id = "demo"
                    url = "{root / 'unused.git'}"
                    """
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            first = Controller(cfg)
            try:
                with self.assertRaisesRegex(RuntimeError, "another Salamanda controller"):
                    Controller(cfg)
            finally:
                first.close()


if __name__ == "__main__":
    unittest.main()
