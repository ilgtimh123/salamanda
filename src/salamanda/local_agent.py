from __future__ import annotations

from pathlib import Path
import fnmatch
import json
import os
import sys
import urllib.error
import urllib.request


ROOT = Path.cwd().resolve()
OLLAMA_URL = os.environ.get("SALAMANDA_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
MODEL = os.environ.get("SALAMANDA_OLLAMA_MODEL", "qwen3:8b")
MAX_STEPS = int(os.environ.get("SALAMANDA_OLLAMA_MAX_STEPS", "30"))
MAX_READ_CHARS = int(os.environ.get("SALAMANDA_OLLAMA_MAX_READ_CHARS", "60000"))
MAX_WRITE_CHARS = int(os.environ.get("SALAMANDA_OLLAMA_MAX_WRITE_CHARS", "250000"))


class ToolError(RuntimeError):
    pass


def safe_path(raw: str, *, for_write: bool = False) -> Path:
    if not raw or raw.startswith("/") or raw.startswith("~"):
        raise ToolError("path must be repository-relative")
    rel = Path(raw)
    if ".." in rel.parts or ".git" in rel.parts:
        raise ToolError("unsafe path")
    target = ROOT / rel
    check = target.parent.resolve() if for_write and not target.exists() else target.resolve()
    if check != ROOT and ROOT not in check.parents:
        raise ToolError("path escapes repository")
    return target


def list_files(pattern: str = "**/*") -> str:
    out: list[str] = []
    for p in ROOT.rglob("*"):
        if len(out) >= 400:
            out.append("... truncated ...")
            break
        if not p.is_file() or ".git" in p.parts:
            continue
        rel = p.relative_to(ROOT).as_posix()
        if fnmatch.fnmatch(rel, pattern):
            out.append(rel)
    return "\n".join(out) or "(no files)"


def read_file(path: str) -> str:
    p = safe_path(path)
    if not p.is_file():
        raise ToolError("file does not exist")
    if p.stat().st_size > 512 * 1024:
        raise ToolError("file too large for local-agent read; use a narrower task or external coding agent")
    text = p.read_text(encoding="utf-8")
    if len(text) > MAX_READ_CHARS:
        return text[:MAX_READ_CHARS] + "\n... truncated ..."
    return text


def write_file(path: str, content: str) -> str:
    if len(content) > MAX_WRITE_CHARS:
        raise ToolError("write content too large")
    p = safe_path(path, for_write=True)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return f"wrote {path} ({len(content)} chars)"


def replace_text(path: str, old: str, new: str) -> str:
    p = safe_path(path)
    text = p.read_text(encoding="utf-8")
    count = text.count(old)
    if count != 1:
        raise ToolError(f"replace requires exactly one match; found {count}")
    updated = text.replace(old, new, 1)
    if len(updated) > MAX_WRITE_CHARS:
        raise ToolError("updated file too large")
    p.write_text(updated, encoding="utf-8")
    return f"replaced text in {path}"


def ollama_chat(messages: list[dict]) -> str:
    payload = json.dumps(
        {
            "model": MODEL,
            "messages": messages,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.1},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Ollama request failed: {exc}") from exc
    try:
        return data["message"]["content"]
    except (KeyError, TypeError) as exc:
        raise RuntimeError(f"unexpected Ollama response: {data!r}") from exc


def main() -> int:
    task_prompt = sys.stdin.read()
    system = """You are a small coding worker operating in one Git repository. You do not own Git.
You must finish the implementation, not just explain it. Work incrementally using exactly one JSON action per response.
Available actions:
- {"action":"list","pattern":"glob"}
- {"action":"read","path":"relative/path"}
- {"action":"write","path":"relative/path","content":"complete file contents"}
- {"action":"replace","path":"relative/path","old":"exact unique text","new":"replacement"}
- {"action":"finish","summary":"what you changed"}
Rules: never use absolute paths, never touch .git, never request shell/Git/credentials, and obey the task's allowed paths. Read files before editing unless creating a new file. Keep actions small and precise. When the requested implementation is complete, return finish."""
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": task_prompt},
    ]

    for step in range(1, MAX_STEPS + 1):
        raw = ollama_chat(messages)
        try:
            action = json.loads(raw)
        except json.JSONDecodeError:
            messages.append({"role": "assistant", "content": raw})
            messages.append({"role": "user", "content": "Invalid JSON. Return exactly one valid JSON action."})
            continue
        if not isinstance(action, dict):
            messages.append({"role": "assistant", "content": raw})
            messages.append({"role": "user", "content": "Action must be a JSON object."})
            continue

        kind = str(action.get("action", ""))
        try:
            if kind == "list":
                result = list_files(str(action.get("pattern", "**/*")))
            elif kind == "read":
                result = read_file(str(action.get("path", "")))
            elif kind == "write":
                result = write_file(str(action.get("path", "")), str(action.get("content", "")))
            elif kind == "replace":
                result = replace_text(
                    str(action.get("path", "")), str(action.get("old", "")), str(action.get("new", ""))
                )
            elif kind == "finish":
                print(str(action.get("summary", "completed")))
                return 0
            else:
                raise ToolError(f"unknown action: {kind!r}")
        except Exception as exc:
            result = f"TOOL_ERROR: {type(exc).__name__}: {exc}"

        messages.append({"role": "assistant", "content": raw})
        messages.append({"role": "user", "content": f"Tool result (step {step}):\n{result}"})

    print(f"local agent exceeded max steps ({MAX_STEPS})", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
