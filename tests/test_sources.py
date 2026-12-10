import json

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
    assert "Lives in Portland (Context: Who Alex is)" in contents  # server stamp removed
    assert "Runs Home Assistant in Docker (Context: Home lab overview)" in contents  # (for=code) removed
    assert "Sam helps with the home-lab (Context: Sam, Alex's brother)" in contents  # [[link]] unwrapped
    assert not any("sk-" in c for c in contents)  # credential dropped
    assert not any("prose line" in c for c in contents)  # only bullets

    overview = by_content["Runs Home Assistant in Docker (Context: Home lab overview)"]
    assert "home-lab" in overview.tags and "overview" not in overview.tags  # project name, not file name
    assert by_content["Sam helps with the home-lab (Context: Sam, Alex's brother)"].memory_type == "person"

    assert "Work context: Alex is a platform engineer at Example Corp." in contents
    assert "Preferences: Prefers concise answers" in contents  # one note per bullet
    assert "Preferences: Uses Linux on the desktop" in contents
    assert "Home Lab — Purpose & context: Alex runs a home lab with a QNAP NAS." in contents
    assert len({n.key for n in notes}) == len(notes)


def test_chatgpt_follows_the_final_branch_only():
    convs = list(open_source(FIXTURES / "chatgpt").conversations())
    assert len(convs) == 1  # the empty conversation is skipped
    c = convs[0]
    assert c.id == "g-1" and c.title == "Bakery name"
    texts = [m.text for m in c.messages]
    assert texts == [
        "What's a good name for my bakery?",
        "How about Rise & Shine?",
        "I'll call it Rise & Shine. It opens in May.",
        "Great choice!",
    ]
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


def test_claude_export_with_claude_code_cloud(tmp_path):
    import shutil

    root = tmp_path / "export"
    shutil.copytree(FIXTURES / "claude_export", root)
    cloud = root / "claude_code_cloud-000" / "claude_code_cloud"
    (cloud / "channels").mkdir(parents=True)

    def write(name, rows):
        (cloud / name).write_text(json.dumps({"claude_code_cloud": rows}))

    write("channels/channels.json", [{"channel_id": "ch1", "content": {"name": "Home Lab"}}])

    def post(i, ts, text=None, account=False, notice=None):
        return {
            "message_id": f"m{i}",
            "channel_id": "ch1",
            "created_at": ts,
            "text": text,
            "notice": notice,
            "author_account_uuid": "acct" if account else None,
            "author_agent_id": None if account else "ag",
        }

    write(
        "channels/messages.json",
        [
            post(1, "2026-11-26T08:00:00Z", "Morning brief: three meetings today."),  # agent only that day...
            post(2, "2026-11-27T08:00:00Z", "Morning brief again."),  # ...and this one: left out
            post(3, "2026-11-26T09:00:00Z", "Which NAS should hold the backups?"),
            post(4, "2026-11-26T09:01:00Z", notice={"text": "", "answers": ["QNAP", "nightly"], "root": "m3"}),
            post(5, "2026-11-26T09:02:00Z", "I'm moving the backups to the QNAP.", account=True),
            post(6, "2026-11-26T09:03:00Z", notice={"text": "Routine finished"}),
        ],
    )
    write(
        "channel_session_transcripts.json",
        [
            {
                "session_id": "cs1",
                "created_at": "2026-11-26T10:00:00Z",
                "role": "user",
                "part": 1,
                "parts": 1,
                "content": [{"type": "text", "text": "Base directory for this skill: /x"}],
            },
            {
                "session_id": "cs1",
                "created_at": "2026-11-26T10:00:01Z",
                "role": "assistant",
                "part": 1,
                "parts": 1,
                "content": [{"type": "tool_use", "name": "post_message"}],
            },
            {
                "session_id": "cs2",
                "created_at": "2026-11-26T11:00:00Z",
                "role": "user",
                "part": 1,
                "parts": 1,
                "content": [{"type": "text", "text": "Use Thursday for deploys."}],
            },
            {
                "session_id": "cs2",
                "created_at": "2026-11-26T11:00:05Z",
                "role": "assistant",
                "part": 1,
                "parts": 3,
                "content": [{"type": "text", "text": "Thursday it"}],
            },
            {
                "session_id": "cs2",
                "created_at": "2026-11-26T11:00:05Z",
                "role": "assistant",
                "part": 2,
                "parts": 3,
                "content": [{"type": "text", "text": " "}],  # only a space: still part of the text
            },
            {
                "session_id": "cs2",
                "created_at": "2026-11-26T11:00:05Z",
                "role": "assistant",
                "part": 3,
                "parts": 3,
                "content": [{"type": "text", "text": "is."}],
            },
            {
                "session_id": "cs3",  # boilerplate as a whole
                "created_at": "2026-11-26T12:00:00Z",
                "role": "user",
                "part": 1,
                "parts": 2,
                "content": [{"type": "text", "text": "Base directory for "}],
            },
            {
                "session_id": "cs3",
                "created_at": "2026-11-26T12:00:00Z",
                "role": "user",
                "part": 2,
                "parts": 2,
                "content": [{"type": "text", "text": "this skill: /x"}],
            },
        ],
    )
    write(
        "channel_memory_files.json",
        [
            {
                "channel": "ch1",
                "path": "/MEMORY.md",
                "updated_at": "2026-11-28T00:00:00Z",
                "content": "# Memory\n\n## Home lab\n- Backups run nightly to the QNAP\n"
                "- [stated] Prefers Tailscale for remote access\n",
            }
        ],
    )

    src = open_source(root)
    assert src.name == "claude-export"
    cloud_convs = [c for c in src.conversations() if c.source == "claude-code-cloud"]
    day, session = cloud_convs
    assert day.title == "Claude Code channel #Home Lab, 2026-11-26" and day.tags == ["home-lab"]
    assert [(m.role, m.text) for m in day.messages] == [
        ("assistant", "Morning brief: three meetings today."),
        ("assistant", "Which NAS should hold the backups?"),
        ("user", "My answer: QNAP; nightly"),
        ("user", "I'm moving the backups to the QNAP."),
    ]
    assert session.id == "session-cs2" and [m.text for m in session.messages] == [
        "Use Thursday for deploys.",
        "Thursday it is.",
    ]
    notes = [n.candidate for n in src.notes() if "claude-code-cloud" in n.candidate.tags]
    assert [n.content for n in notes] == [
        "Home lab: Backups run nightly to the QNAP",
        "Home lab: Prefers Tailscale for remote access",
    ]
    assert notes[0].date == "2026-11-28" and "home-lab" in notes[0].tags
