from pathlib import Path

path = Path("tests/test_integration.py")
text = path.read_text(encoding="utf-8")
old_code = '"p=Path(\'src/result.txt\'); p.parent.mkdir(parents=True, exist_ok=True); "\n                "p.write_text(\'ran\\\\n\')"'
new_code = '"p=Path(\'src/result.txt\'); p.parent.mkdir(parents=True, exist_ok=True); "\n                "p.write_bytes(b\'ran\')"'
if old_code not in text:
    raise SystemExit("pause fixture command anchor not found")
text = text.replace(old_code, new_code, 1)
old_assert = 'self.assertEqual((verify / "src" / "result.txt").read_text(), "ran\\\\n")'
new_assert = 'self.assertEqual((verify / "src" / "result.txt").read_bytes(), b"ran")'
if old_assert not in text:
    raise SystemExit("pause fixture assertion anchor not found")
text = text.replace(old_assert, new_assert, 1)
path.write_text(text, encoding="utf-8")
print("dashboard pause fixture repaired")
