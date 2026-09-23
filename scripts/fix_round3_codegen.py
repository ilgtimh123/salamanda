from __future__ import annotations

from pathlib import Path

p = Path(__file__).resolve().parents[1] / "src/salamanda/repository_manager.py"
text = p.read_text(encoding="utf-8")
start_marker = "                    destructive_words = (\n"
end_marker = "                    if any(word in lowered_script for word in destructive_words):\n"
start = text.index(start_marker)
end = text.index(end_marker, start)
replacement = r'''                    destructive_words = (
                        "rm ", "rm\t", "rm\n", "git clean", "git reset",
                        "mkfs", "drop database", "truncate table",
                    )
'''
p.write_text(text[:start] + replacement + text[end:], encoding="utf-8")
print("Normalized destructive_words code generation")
