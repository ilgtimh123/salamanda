from pathlib import Path
import re

path = Path("tests/test_integration.py")
text = path.read_text(encoding="utf-8")
start = text.find("    def test_scheduler_pause_blocks_new_dispatch_but_resume_runs_it(self):")
end = text.find("    def ", start + 8)
if start < 0 or end < 0:
    raise SystemExit("pause test function boundaries not found")
block = text[start:end]

block, count = re.subn(
    r'"p\.write_text\(\'ran(?:\\+n)?\'\)"',
    '"p.write_bytes(b\'ran\')"',
    block,
    count=1,
)
if count != 1:
    raise SystemExit("pause fixture command anchor not found")

block, count = re.subn(
    r'self\.assertEqual\(\(verify / "src" / "result\.txt"\)\.read_text\(\),\s*"ran(?:\\+n)?"\)',
    'self.assertEqual((verify / "src" / "result.txt").read_bytes(), b"ran")',
    block,
    count=1,
)
if count != 1:
    raise SystemExit("pause fixture assertion anchor not found")

path.write_text(text[:start] + block + text[end:], encoding="utf-8")
print("dashboard pause fixture repaired")
