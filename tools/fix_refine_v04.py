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
end_marker = "\n# Monitor must never block"
end = text.find(end_marker, second)
if end < 0:
    raise RuntimeError("health refinement section end not found")
replacement = '''p = ROOT / "src/salamanda/health.py"
health_text = p.read_text(encoding="utf-8")
health_start = health_text.find('    if heartbeat_status == "STALE":\\n')
health_end = health_text.find('    return HealthSnapshot(\\n', health_start)
if health_start < 0 or health_end < 0:
    raise RuntimeError("health.py derived-state markers not found")
new_health_block = ''' + '"""' + '''    if heartbeat_status == "STALE":
        health_status = "STALLED"
        reason = (
            f"heartbeat stale for {heartbeat_age:.1f}s "
            f"(limit={spec.stale_after_seconds}s)"
        )
    elif parse_error is not None:
        health_status = "UNKNOWN"
        reason = f"health JSON unreadable: {parse_error}"
    elif progress_status == "REGRESSED":
        health_status = "UNKNOWN"
        reason = (
            f"progress regressed from {previous_progress!r} "
            f"to {progress!r}"
        )
    elif progress_stalled:
        health_status = "STALLED"
        reason = (
            f"progress unchanged for {now - last_change:.1f}s "
            f"(limit={spec.progress_stale_after_seconds}s)"
        )
    else:
        health_status = "HEALTHY"
        reason = "heartbeat fresh"
        if spec.progress_key is not None:
            reason += f"; progress={progress_status.lower()}"

''' + '"""' + '''
p.write_text(
    health_text[:health_start] + new_health_block + health_text[health_end:],
    encoding="utf-8",
)
'''
text = text[:second] + replacement + text[end:]
text = text.replace(
    '    @unittest.skipUnless(subprocess.run(["which", "git"], stdout=subprocess.DEVNULL).returncode == 0, "git required")',
    '@unittest.skipUnless(subprocess.run(["which", "git"], stdout=subprocess.DEVNULL).returncode == 0, "git required")',
    1,
)
text = text.replace(
    '    class StatusPublicationTests(unittest.TestCase):',
    'class StatusPublicationTests(unittest.TestCase):',
    1,
)
# The refinement payload is itself a raw triple-quoted string. Reduce the two
# literal backslashes after f""" to one so generated test code uses Python's
# standard newline-suppression form instead of writing a leading backslash.
text = text.replace('f"""\\\\', 'f"""\\', 2)
path.write_text(text, encoding="utf-8")
