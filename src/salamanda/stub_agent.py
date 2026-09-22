"""Safe placeholder agent.

It consumes the prompt and exits successfully without editing code. Replace the
configured command with Codex/OpenCode/Aider/your local tool-using agent before
using Salamanda for implementation work.
"""
from __future__ import annotations
import sys


def main() -> int:
    _ = sys.stdin.read()
    print("Salamanda stub agent: no edits performed. Configure [agent].command for real work.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
