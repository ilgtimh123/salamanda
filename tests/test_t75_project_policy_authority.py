from salamanda.runtime_context import build_compact_record, select_runtime_context


def test_catalog_policy_path_is_raw_when_declared_authoritative():
    raw = "MUST READ\n" + ("policy detail\n" * 200)
    locator = "repo://nguyen1234asdasd/aff/GPT_MUST_READ_BEFORE_DOING.md"
    compact = build_compact_record(raw, locator)
    assert compact.compact_text != raw

    selected = select_runtime_context(
        raw,
        locator,
        enabled=True,
        cached_record=compact,
        authoritative=True,
    )
    assert selected.text == raw
    assert selected.used_compact is False
    assert selected.reason == "AUTHORITATIVE_RAW"


def test_dynamic_policy_filename_does_not_need_hardcoded_marker():
    raw = "project-specific authoritative policy\n" * 100
    locator = "repo://example/project/policies/FUTURE_POLICY_NAME_42.md"
    compact = build_compact_record(raw, locator)

    ordinary = select_runtime_context(raw, locator, enabled=True, cached_record=compact)
    assert ordinary.used_compact is True

    authoritative = select_runtime_context(
        raw,
        locator,
        enabled=True,
        cached_record=compact,
        authoritative=True,
    )
    assert authoritative.used_compact is False
    assert authoritative.text == raw


def test_authoritative_flag_outranks_valid_cached_compact():
    raw = "line\n" * 1000
    locator = "runtime://project-policy/current"
    compact = build_compact_record(raw, locator)
    selected = select_runtime_context(
        raw,
        locator,
        enabled=True,
        cached_record=compact,
        authoritative=True,
    )
    assert selected.reason == "AUTHORITATIVE_RAW"
    assert selected.raw_sha256 == compact.raw_sha256
