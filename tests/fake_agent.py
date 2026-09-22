from pathlib import Path
import sys

_ = sys.stdin.read()
p = Path("src") / "result.txt"
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text("implemented by fake agent\n", encoding="utf-8")
print("fake agent completed")
