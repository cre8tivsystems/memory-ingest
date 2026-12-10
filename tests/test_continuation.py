from dataclasses import replace

from memory_ingest.jobs import run_extract
from memory_ingest.models import Conversation, Message
from memory_ingest.pipeline import model_inputs
from memory_ingest.pipeline.continuation import message_hashes, messages_already_done, new_part
from memory_ingest.sources.base import Source
from memory_ingest.store import Store

from .conftest import FakeLLM


def conv(n: int, updated: str = "2025-05-01T10:00:00Z", **kw) -> Conversation:
    msgs = [
        Message("user" if i % 2 == 0 else "assistant", f"message {i}", f"2025-05-01T09:{i:02d}:00Z") for i in range(n)
    ]
    return Conversation("test", "c1", "Planning", "2025-05-01T09:00:00Z", updated, msgs, summary="All of it", **kw)


class ListSource(Source):
    name = "test"

    def __init__(self, convs):
        super().__init__(".")
        self.convs = convs

    @classmethod
    def detect(cls, path):
        return False

    def conversations(self):
        return iter(self.convs)


def test_new_part_keeps_two_messages_of_context():
    c = conv(6)
    assert new_part(c, 0) is c  # never processed: everything
    assert new_part(c, 6) is None  # nothing new
    assert new_part(c, 9) is c  # it shrank (edited): start over
    part = new_part(c, 4)
    assert [m.text for m in part.messages] == ["message 2", "message 3", "message 4", "message 5"]
    assert part.context == 2 and part.summary == "" and part.created_at == "2025-05-01T09:04:00Z"
    assert part.key == c.key and part.ref == c.ref
    [inp] = model_inputs(part)
    assert "[User, earlier] message 2" in inp and "[Assistant, earlier] message 3" in inp
    assert "[User] message 4" in inp and "extract nothing from them" in inp
    assert "All of it" not in inp


def test_progress_falls_back_to_the_last_processed_version():
    c = conv(6)
    assert messages_already_done(c, message_hashes(c.messages[:3]), None) == 3
    assert messages_already_done(c, message_hashes(c.messages), None) == 6
    assert messages_already_done(c, None, None) == 0
    assert messages_already_done(c, None, "2025-05-01T09:02:30+00:00") == 3  # messages 0-2 are no later
    undated = replace(c, messages=[replace(m, created_at="") for m in c.messages])
    assert messages_already_done(undated, None, "2025-05-01T09:02:30Z") == 0


def test_a_continued_conversation_only_sends_new_messages(settings):
    store = Store(settings.db)
    llm = FakeLLM({"message 0": [{"content": "Blake planned the first part of the trip."}]})
    first = run_extract(settings, ListSource([conv(4)]), store, llm=llm, include_notes=False)
    assert first.conversations_done == 1 and store.messages_done("test:c1") == 4

    # The conversation continues: two more messages and a new version.
    longer = conv(6, updated="2025-05-02T10:00:00Z")
    llm2 = FakeLLM({"message 5": [{"content": "Blake booked the second part of the trip."}]})
    second = run_extract(settings, ListSource([longer]), store, llm=llm2, include_notes=False)
    assert second.conversations_done == 1 and second.candidates_added == 1
    assert len(llm2.calls) == 1
    sent = llm2.calls[0]
    assert "message 0" not in sent and "message 1" not in sent  # already extracted
    assert "[User, earlier] message 2" in sent and "[User] message 4" in sent
    assert store.messages_done("test:c1") == 6
    pending = sorted(r["content"] for r in store.candidates("pending"))
    assert pending == [
        "[2025-05-01] Blake booked the second part of the trip.",
        "[2025-05-01] Blake planned the first part of the trip.",
    ]

    # A new version with no new messages (e.g. renamed) is marked done without the model.
    renamed = replace(longer, title="Trip", updated_at="2025-05-03T10:00:00Z")
    llm3 = FakeLLM()
    third = run_extract(settings, ListSource([renamed]), store, llm=llm3, include_notes=False)
    assert third.conversations_unchanged == 1 and llm3.calls == []
    assert store.is_done(renamed.key)
    store.close()


def test_nothing_new_means_the_model_is_never_contacted(settings):
    store = Store(settings.db)
    run_extract(settings, ListSource([conv(4)]), store, llm=FakeLLM(), include_notes=False)
    renamed = replace(conv(4), updated_at="2025-06-01T00:00:00Z")

    def offline():
        raise ConnectionError("model offline")

    stats = run_extract(settings, ListSource([renamed]), store, llm_factory=offline, include_notes=False)
    assert stats.conversations_unchanged == 1
    store.close()


def test_databases_without_progress_use_the_processed_version(settings):
    """Upgrading: the conversation was processed before the progress table existed."""
    store = Store(settings.db)
    old = conv(4, updated="2025-05-01T09:03:00Z")
    store.mark(old.key, 0, old.title, "done", 1)  # as an older version would have left it
    llm = FakeLLM()
    run_extract(settings, ListSource([conv(6, updated="2025-05-02T00:00:00Z")]), store, llm=llm, include_notes=False)
    assert "message 1" not in llm.calls[0] and "[User] message 4" in llm.calls[0]
    store.close()


def test_quiet_after_leaves_recent_conversations_for_later(settings):
    store = Store(settings.db)
    recent = replace(conv(4), id="c2", updated_at="2025-05-01T12:00:00Z")
    stats = run_extract(
        settings,
        ListSource([conv(4), recent]),
        store,
        llm=FakeLLM(),
        include_notes=False,
        quiet_after="2025-05-01T11:00:00+00:00",
    )
    assert stats.conversations_done == 1 and not store.is_done(recent.key)
    store.close()


def test_an_edited_message_is_extracted_again_from_the_edit(settings):
    store = Store(settings.db)
    run_extract(settings, ListSource([conv(6)]), store, llm=FakeLLM(), include_notes=False)
    # Same length, but message 3 was edited (or another branch was chosen): from there on is new.
    edited = conv(6, updated="2025-05-02T10:00:00Z")
    edited.messages[3] = replace(edited.messages[3], text="message 3, edited")
    llm = FakeLLM()
    stats = run_extract(settings, ListSource([edited]), store, llm=llm, include_notes=False)
    assert stats.conversations_done == 1 and stats.conversations_unchanged == 0
    sent = llm.calls[0]
    assert "message 0" not in sent and "[User, earlier] message 2" in sent
    assert "[Assistant] message 3, edited" in sent and "[Assistant] message 5" in sent
    store.close()


def test_times_without_a_timezone_are_taken_as_utc(settings):
    store = Store(settings.db)
    naive = replace(conv(2), id="c2", updated_at="2025-05-01T12:00:00")  # no zone
    stats = run_extract(
        settings,
        ListSource([conv(2), naive]),
        store,
        llm=FakeLLM(),
        include_notes=False,
        quiet_after="2025-05-01T11:00:00+00:00",
    )
    assert stats.conversations_total == 1 and stats.conversations_done == 1
    store.close()
