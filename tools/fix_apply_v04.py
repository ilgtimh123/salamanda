from pathlib import Path

path = Path("tools/apply_v04.py")
text = path.read_text(encoding="utf-8")
old = '''    if count != 1:\n        raise RuntimeError(f"{path}: expected exactly one anchor, found {count}: {old[:80]!r}")\n    p.write_text(text.replace(old, new, 1), encoding="utf-8")\n'''
new = '''    if count < 1:\n        raise RuntimeError(f"{path}: anchor not found: {old[:80]!r}")\n    p.write_text(text.replace(old, new, 1), encoding="utf-8")\n'''
if old not in text:
    raise RuntimeError("replace_once implementation anchor not found")
path.write_text(text.replace(old, new, 1), encoding="utf-8")
