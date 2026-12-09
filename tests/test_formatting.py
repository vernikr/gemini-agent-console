from gemini_agent_console.formatting import format_bytes


def test_format_bytes_handles_unknown_and_binary_units() -> None:
    assert format_bytes(None) == "—"
    assert format_bytes(0) == "0 B"
    assert format_bytes(1024) == "1.0 KiB"
    assert format_bytes(1536) == "1.5 KiB"
