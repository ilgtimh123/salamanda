from pathlib import Path
import textwrap

ROOT = Path(__file__).resolve().parents[1]
path = ROOT / "tests/test_health.py"
text = path.read_text(encoding="utf-8")
start_marker = "\n\n        def test_restart_preserves_progress_stale_timer_and_does_not_change_execution_state(self):\n"
end_marker = "\n\n@unittest.skipUnless"
start = text.find(start_marker)
if start < 0:
    raise RuntimeError("nested restart health test not found")
end = text.find(end_marker, start)
if end < 0:
    raise RuntimeError("status publication class marker not found")
block = text[start + 2:end]
fixed = textwrap.indent(textwrap.dedent(block), "    ")
text = text[: start + 2] + fixed + text[end:]
path.write_text(text, encoding="utf-8")

# Fail locally if the corrected test is not at class-method indentation.
corrected = path.read_text(encoding="utf-8")
needle = "    def test_restart_preserves_progress_stale_timer_and_does_not_change_execution_state(self):"
if needle not in corrected:
    raise RuntimeError("restart test indentation correction failed")

(ROOT / "tools" / "finalize_v04.py").unlink(missing_ok=True)
(ROOT / ".github" / "workflows" / "finalize-v04.yml").unlink(missing_ok=True)
