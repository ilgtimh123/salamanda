from pathlib import Path
import unittest


class LocalAgentPathTests(unittest.TestCase):
    def test_source_declares_git_and_parent_path_guards(self):
        source = (Path(__file__).parents[1] / "src" / "salamanda" / "local_agent.py").read_text()
        self.assertIn('".." in rel.parts', source)
        self.assertIn('".git" in rel.parts', source)
        self.assertIn('path escapes repository', source)


if __name__ == "__main__":
    unittest.main()
