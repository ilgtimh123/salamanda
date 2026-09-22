from pathlib import Path

path = Path("tools/refine_v04.py")
text = path.read_text(encoding="utf-8")
start_marker = '''replace_once(\n    "src/salamanda/health.py",\n    '''
first = text.find(start_marker)
if first < 0:
    raise RuntimeError("first health refinement block not found")
second = text.find(start_marker, first + len(start_marker))
if second < 0:
    raise RuntimeError("second health refinement block not found")
end = text.find("\n)\n\n# Monitor must never block", second)
if end < 0:
    raise RuntimeError("second health refinement block end not found")
end += len("\n)\n")
replacement = """replace_once(
    \"src/salamanda/health.py\",
    '''        if heartbeat_status == \"STALE\":\\n            health_status = \"STALLED\"\\n            reason = (\\n                f\"heartbeat stale for {heartbeat_age:.1f}s \"\\n                f\"(limit={spec.stale_after_seconds}s)\"\\n            )\\n        elif progress_stalled:\\n            health_status = \"STALLED\"\\n            reason = (\\n                f\"progress unchanged for {now - last_change:.1f}s \"\\n                f\"(limit={spec.progress_stale_after_seconds}s)\"\\n            )\\n        elif parse_error is not None:\\n            health_status = \"UNKNOWN\"\\n            reason = f\"health JSON unreadable: {parse_error}\"\\n        else:\\n''',
    '''        if heartbeat_status == \"STALE\":\\n            health_status = \"STALLED\"\\n            reason = (\\n                f\"heartbeat stale for {heartbeat_age:.1f}s \"\\n                f\"(limit={spec.stale_after_seconds}s)\"\\n            )\\n        elif parse_error is not None:\\n            health_status = \"UNKNOWN\"\\n            reason = f\"health JSON unreadable: {parse_error}\"\\n        elif progress_status == \"REGRESSED\":\\n            health_status = \"UNKNOWN\"\\n            reason = (\\n                f\"progress regressed from {previous_progress!r} \"\\n                f\"to {progress!r}\"\\n            )\\n        elif progress_stalled:\\n            health_status = \"STALLED\"\\n            reason = (\\n                f\"progress unchanged for {now - last_change:.1f}s \"\\n                f\"(limit={spec.progress_stale_after_seconds}s)\"\\n            )\\n        else:\\n''',
)
"""
path.write_text(text[:second] + replacement + text[end:], encoding="utf-8")
