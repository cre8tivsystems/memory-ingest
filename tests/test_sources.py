from memory_ingest.sources import ChatGPTExport, ClaudeCodeSessions, ClaudeExport, open_source

from .conftest import FIXTURES


def test_detection_picks_the_right_adapter():
    assert isinstance(open_source(FIXTURES / "claude_export"), ClaudeExport)
    assert isinstance(open_source(FIXTURES / "chatgpt"), ChatGPTExport)
    assert isinstance(open_source(FIXTURES / "chatgpt" / "conversations.json"), ChatGPTExport)
    assert isinstance(open_source(FIXTURES / "claude_code"), ClaudeCodeSessions)


def test_claude_export_conversations():
    convs = {c.id: c for c in open_source(FIXTURES / "claude_export").conversations()}
    assert set(convs) == {"c-1", "c-3"}  # c-2 has no messages
    c = convs["c-1"]
    assert c.title == "Choosing a NAS"
    assert c.date == "2025-03-01"
    assert c.summary.startswith("Alex compared")
    assert [m.role for m in c.messages] == ["user", "assistant", "user"]
    assert c.messages[1].text == "Both work; QNAP has more containers support."  # text blocks only
    assert c.key == "claude-export:c-1:2025-03-01T11:00:00Z"


def test_claude_export_notes_are_clean_and_labelled():
    notes = list(open_source(FIXTURES / "claude_export").notes())
    by_content = {n.candidate.content: n.candidate for n in notes}
    contents = list(by_content)

    assert "Name: Alex Rivera (Context: Who Alex is)" in contents
    assert "Lives in Portland (Context: Who Alex is)" in contents          # server stamp removed
    assert "Runs Home Assistant in Docker (Context: Home lab overview)" in contents  # (for=code) removed
    assert "Sam helps with the home-lab (Context: Sam, Alex's brother)" in contents  # [[link]] unwrapped
    assert not any("sk-" in c for c in contents)                           # credential dropped
    assert not any("prose line" in c for c in contents)                     # only bullets

    overview = by_content["Runs Home Assistant in Docker (Context: Home lab overview)"]
    assert "home-lab" in overview.tags and "overview" not in overview.tags   # project name, not file name
    assert by_content["Sam helps with the home-lab (Context: Sam, Alex's brother)"].memory_type == "person"

    assert "Work context: Alex is a platform engineer at Example Corp." in contents
    assert "Preferences: Prefers concise answers" in contents               # one note per bullet
    assert "Preferences: Uses Linux on the desktop" in contents
    assert "Home Lab — Purpose & context: Alex runs a home lab with a QNAP NAS." in contents
    assert len({n.key for n in notes}) == len(notes)


def test_chatgpt_follows_the_final_branch_only():
    convs = list(open_source(FIXTURES / "chatgpt").conversations())
    assert len(convs) == 1  # the empty conversation is skipped
    c = convs[0]
    assert c.id == "g-1" and c.title == "Bakery name"
    texts = [m.text for m in c.messages]
    assert texts == ["What's a good name for my bakery?", "How about Rise & Shine?",
                     "I'll call it Rise & Shine. It opens in May.", "Great choice!"]
    assert c.created_at.startswith("2023-11-14")


def test_claude_code_keeps_typed_text_only():
    convs = list(open_source(FIXTURES / "claude_code").conversations())
    assert len(convs) == 1  # subagent transcript skipped
    c = convs[0]
    assert c.title == "Fix login redirect"
    assert c.tags == ["webapp"]
    assert [m.text for m in c.messages] == [
        "The login redirect loops. We use NextAuth with a custom basePath.",
        "The basePath must also be set in NEXTAUTH_URL.",
        "That fixed it, thanks.",
    ]
    assert c.created_at == "2025-06-01T12:00:05Z" and c.updated_at == "2025-06-01T12:05:00Z"
