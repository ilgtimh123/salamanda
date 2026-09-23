from pathlib import Path

repo = Path(__file__).resolve().parents[1]
source_path = repo / "src/salamanda/repository_manager.py"
test_path = repo / "tests/test_audit_hardening.py"

source = source_path.read_text(encoding="utf-8")
marker = "    def install_policy_to_remote(self, repo: ManagedRepo) -> dict[str, Any]:\n"
helper = '''    @staticmethod
    def _managed_write_path(root: Path, relative: str) -> Path:
        """Return a managed policy path only when it cannot escape the clone.

        Git repositories may contain symlinks. Refuse symlinked parent
        components and symlink targets before the policy installer reads or
        writes any Salamanda-managed file.
        """
        rel = Path(relative)
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise ValueError(f"unsafe managed policy path: {relative!r}")

        root_real = root.resolve(strict=True)
        current = root
        for part in rel.parts[:-1]:
            current = current / part
            if current.is_symlink():
                raise ValueError(f"managed policy path crosses symlink: {relative!r}")
            if current.exists() and not current.is_dir():
                raise ValueError(f"managed policy parent is not a directory: {relative!r}")
            current.mkdir(exist_ok=True)
            resolved_parent = current.resolve(strict=True)
            if resolved_parent != root_real and root_real not in resolved_parent.parents:
                raise ValueError(f"managed policy path escapes clone: {relative!r}")

        target = root / rel
        if target.is_symlink():
            raise ValueError(f"managed policy target is a symlink: {relative!r}")
        if target.exists() and not target.is_file():
            raise ValueError(f"managed policy target is not a regular file: {relative!r}")
        resolved_target = target.resolve(strict=False)
        if resolved_target != root_real and root_real not in resolved_target.parents:
            raise ValueError(f"managed policy path escapes clone: {relative!r}")
        return target

'''
if helper not in source:
    if marker not in source:
        raise SystemExit("install_policy_to_remote marker not found")
    source = source.replace(marker, helper + marker, 1)

replacements = {
'''            managed_policy = root / POLICY_RELATIVE_PATH
            managed_policy.parent.mkdir(parents=True, exist_ok=True)
''': '''            managed_policy = self._managed_write_path(root, POLICY_RELATIVE_PATH)
''',
'''            meta = root / POLICY_META_PATH
''': '''            meta = self._managed_write_path(root, POLICY_META_PATH)
''',
'''            context = root / PROJECT_CONTEXT_PATH
            if not context.exists():
                context.parent.mkdir(parents=True, exist_ok=True)
''': '''            context = self._managed_write_path(root, PROJECT_CONTEXT_PATH)
            if not context.exists():
''',
'''            root_policy = root / ROOT_POLICY_PATH
''': '''            root_policy = self._managed_write_path(root, ROOT_POLICY_PATH)
''',
}
for old, new in replacements.items():
    if old in source:
        source = source.replace(old, new, 1)
    elif new not in source:
        raise SystemExit(f"expected source snippet not found: {old!r}")
source_path.write_text(source, encoding="utf-8")

tests = test_path.read_text(encoding="utf-8")
insert_before = "\n    def test_atomic_claim_respects_pause(self):\n"
new_tests = r'''
    def test_managed_policy_path_rejects_agent_symlink_escape(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "repo"
            outside = base / "outside"
            root.mkdir()
            outside.mkdir()
            (root / ".agent").symlink_to(outside, target_is_directory=True)

            with self.assertRaisesRegex(ValueError, "symlink"):
                RepositoryRegistry._managed_write_path(root, POLICY_RELATIVE_PATH)
            self.assertFalse((outside / "policy" / "GPT_MUST_READ_BEFORE_DOING.md").exists())

    def test_managed_policy_path_rejects_root_policy_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "repo"
            outside = base / "outside"
            root.mkdir()
            outside.mkdir()
            victim = outside / "victim.txt"
            victim.write_text("unchanged", encoding="utf-8")
            (root / "GPT_MUST_READ_BEFORE_DOING.md").symlink_to(victim)

            with self.assertRaisesRegex(ValueError, "symlink"):
                RepositoryRegistry._managed_write_path(root, "GPT_MUST_READ_BEFORE_DOING.md")
            self.assertEqual(victim.read_text(encoding="utf-8"), "unchanged")
'''
if new_tests not in tests:
    if insert_before not in tests:
        raise SystemExit("test insertion marker not found")
    tests = tests.replace(insert_before, "\n" + new_tests + insert_before, 1)
test_path.write_text(tests, encoding="utf-8")
