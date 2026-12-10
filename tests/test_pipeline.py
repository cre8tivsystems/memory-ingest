import pytest

from memory_ingest.llm import LLMError, parse_memories
from memory_ingest.models import Conversation, Message
from memory_ingest.pipeline import build_prompt, clean_candidates, contains_secret, model_inputs


def conv(text_len: int, summary: str = "") -> Conversation:
    return Conversation(source="test", id="x", title="T", created_at="2025-01-02T00:00:00Z",
                        updated_at="2025-01-02T00:00:00Z", summary=summary,
                        messages=[Message("user", "a" * text_len)])


def test_short_conversation_is_one_input_with_context():
    [inp] = model_inputs(conv(100, summary="S"))
    assert "Title: T" in inp and "Date: 2025-01-02" in inp and "Summary written at the time:\nS" in inp


def test_long_conversation_is_chunked_with_overlap_and_nothing_dropped():
    inputs = model_inputs(conv(25_000), chunk_chars=10_000, overlap_chars=1_000)
    assert len(inputs) == 3
    assert all("part" in i and "Title: T" in i for i in inputs)
    covered = sum(i.count("a") for i in inputs)
    assert covered >= 25_000


def test_overlap_must_be_smaller_than_chunk():
    with pytest.raises(ValueError):
        model_inputs(conv(10), chunk_chars=100, overlap_chars=100)


@pytest.mark.parametrize("text", [
    "The key is sk-proj-abcdefghijklmnopqrstuvwx",
    "Use ghp_abcdefghijklmnopqrstuvwxyz0123456789",
    "password: hunter2hunter2",
    "Connect with postgres://admin:s3cretpw@db.internal:5432/app",
    "Card 4111 1111 1111 1111 on file",
    "token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
])
def test_credentials_are_detected(text):
    assert contains_secret(text)


@pytest.mark.parametrize("text", [
    "Alex prefers Postgres over MySQL for new projects.",
    "The password manager Alex uses is Bitwarden.",
    "Order 20261209103400 shipped",  # long digit run that is not a card number
    "Runs on port 8000 behind a Cloudflare tunnel.",
])
def test_ordinary_text_is_not_flagged(text):
    assert not contains_secret(text)


def test_prompt_uses_subject_and_limit(tmp_path):
    p = build_prompt("Alex", 7)
    assert "for Alex" in p and "At most 7" in p and '{"memories"' in p
    assert "for the user" in build_prompt("", 12)
    custom = tmp_path / "p.txt"
    custom.write_text("Remember things about {subject}, max {max_memories}.")
    assert build_prompt("Sam", 3, str(custom)) == "Remember things about Sam, max 3."


def test_parse_memories_tolerates_wrapping():
    assert parse_memories('<think>x</think>```json\n{"memories": [{"content": "a"}]}\n```') == [{"content": "a"}]
    assert parse_memories('Sure! {"memories": []} hope that helps') == []
    with pytest.raises(LLMError):
        parse_memories("no json here")
    with pytest.raises(LLMError):
        parse_memories('{"facts": []}')


def test_clean_candidates_filters_dedupes_and_labels():
    c = conv(10)
    c.tags = ["webapp"]
    raw = [
        {"content": "Alex chose NextAuth for the web app.", "type": "decision", "tags": ["Web App", "Auth!"]},
        {"content": "Alex chose NextAuth for the web app.", "type": "decision"},      # duplicate
        {"content": "short"},                                                           # too short
        {"content": "Alex's api_key = sk-abcdefghijklmnopqrstuvwx", "type": "fact"},    # credential
        {"content": "Alex likes tea in the morning.", "type": "nonsense"},              # unknown type
    ]
    out = clean_candidates(raw, c)
    assert [x.content for x in out] == ["[2025-01-02] Alex chose NextAuth for the web app.",
                                        "[2025-01-02] Alex likes tea in the morning."]
    assert out[0].memory_type == "decision" and out[1].memory_type == "fact"
    assert out[0].tags == ["auth", "test", "web-app", "webapp"]
    assert out[0].origin == "test:conversation:x"
    assert clean_candidates(raw[:1], c, date_prefix=False)[0].content.startswith("Alex chose")


def test_redact_replaces_credentials_and_keeps_the_rest():
    from memory_ingest.pipeline.filters import contains_secret, redact

    cases = {
        "key sk-ant-abcdefghijklmnopqrstuv here": "key [redacted] here",
        "card 4111 1111 1111 1111 ok": "card [redacted] ok",
        "order 1234567890123 ok": "order 1234567890123 ok",  # not a card number (Luhn)
        "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\nafter": "[redacted]\nafter",
        "plain text about NextAuth": "plain text about NextAuth",
    }
    for text, want in cases.items():
        assert redact(text) == want
    assert not contains_secret(redact("postgres://user:hunter22@db/x and ghp_" + "a" * 30))
