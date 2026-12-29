"""Session store round trips against a real Valkey.

These run only when ``GATEWAY_TEST_VALKEY_URL`` points at a disposable Valkey,
for example ``redis://127.0.0.1:6390/15``. Every test uses its own key prefix
and removes its keys afterwards, but the database should still be one nothing
else uses.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Coroutine, TypeVar

import orjson
import pytest
import redis.asyncio as redis

from app.backend import ChatResponseReader
from app.session_store import SessionExchange, SessionStore, content_hash

T = TypeVar("T")

VALKEY_URL = os.getenv("GATEWAY_TEST_VALKEY_URL", "")

pytestmark = pytest.mark.skipif(
    not VALKEY_URL,
    reason="GATEWAY_TEST_VALKEY_URL is not set: no disposable Valkey to test against",
)


def run(coro: Coroutine[Any, Any, T]) -> T:
    """Run one coroutine to completion."""

    return asyncio.run(coro)


def answer(content: str) -> Any:
    """Return a backend turn that answers with ``content``."""

    return ChatResponseReader.turn_from_body(
        orjson.dumps(
            {
                "model": "test-model",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 7, "completion_tokens": 2},
            }
        )
    )


def exchange(session_id: str, messages: list[Any], content: str, **overrides: Any) -> SessionExchange:
    """Return one successful exchange."""

    fields: dict[str, Any] = {
        "session_id": session_id,
        "request_id": uuid.uuid4().hex,
        "messages": messages,
        "started_at": "2026-09-10T09:00:00+00:00",
        "finished_at": "2026-09-10T09:00:01+00:00",
        "status_code": 200,
        "turn": answer(content),
    }
    fields.update(overrides)

    return SessionExchange(**fields)


@pytest.fixture()
def prefix() -> Any:
    """Yield a key prefix unique to one test, and delete its keys afterwards."""

    value = f"test:{uuid.uuid4().hex}:"
    yield value

    async def cleanup() -> None:
        client = redis.Redis.from_url(VALKEY_URL)
        keys = [key async for key in client.scan_iter(match=f"{value}*")]
        if keys:
            await client.delete(*keys)
        await client.aclose()

    run(cleanup())


def make_store(prefix: str) -> SessionStore:
    """Return a session store on the test Valkey."""

    return SessionStore(api_url=VALKEY_URL, prefix=prefix, ttl_sec=600, max_connections=4)


def test_written_turns_read_back_as_one_session(prefix: str) -> None:
    """Two exchanges become one session with shared messages."""

    store = make_store(prefix)
    system = {"role": "system", "content": "ты помощник"}
    tools = [{"type": "function", "function": {"name": "f"}}]

    async def scenario() -> tuple[Any, Any, Any]:
        first = await store.record_exchange(
            exchange("s1", [system, {"role": "user", "content": "u1"}], "a1", tools=tools)
        )
        second = await store.record_exchange(
            exchange(
                "s1",
                [system, {"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"},
                 {"role": "user", "content": "u2"}],
                "a2",
                tools=tools,
                started_at="2026-09-10T09:01:00+00:00",
                finished_at="2026-09-10T09:01:01+00:00",
            )
        )
        session = await store.get_session("s1")
        await store.close()
        return first, second, session

    first, second, session = run(scenario())

    assert first.saved and first.turn_cnt == 1
    assert second.saved and second.turn_cnt == 2
    assert session["metadata"]["message_cnt"] == 5
    assert session["metadata"]["tools_cnt"] == 1
    assert session["metadata"]["turn_cnt"] == 2
    assert session["metadata"]["totals"]["prompt_tokens"] == 14
    assert session["metadata"]["created_at"] == "2026-09-10T09:00:00+00:00"
    assert 0 < session["metadata"]["expires_in_sec"] <= 600
    assert session["messages"][session["turns"][1]["output"]]["content"] == "a2"
    assert session["turns"][0]["tools"] == content_hash(tools)[0]


def test_concurrent_writes_keep_every_turn(prefix: str) -> None:
    """Writes never read, so racing requests cannot drop each other."""

    store = make_store(prefix)

    async def scenario() -> Any:
        await asyncio.gather(
            *(
                store.record_exchange(exchange("race", [{"role": "user", "content": f"u{index}"}], f"a{index}"))
                for index in range(20)
            )
        )
        session = await store.get_session("race")
        await store.close()
        return session

    session = run(scenario())

    assert session["metadata"]["turn_cnt"] == 20
    assert session["metadata"]["totals"]["requests"] == 20
    assert session["metadata"]["message_cnt"] == 40


def test_session_list_and_missing_session(prefix: str) -> None:
    """The list finds every session; an unknown id reads as absent."""

    store = make_store(prefix)

    async def scenario() -> tuple[Any, Any]:
        for session_id in ("one", "two"):
            await store.record_exchange(exchange(session_id, [{"role": "user", "content": "u"}], "a"))

        listing = await store.list_sessions()
        missing = await store.get_session("nope")
        await store.close()
        return listing, missing

    listing, missing = run(scenario())

    assert {entry["session_id"] for entry in listing} == {"one", "two"}
    assert all(entry["turn_cnt"] == 1 and entry["message_cnt"] == 2 for entry in listing)
    assert all(entry["model"] == "test-model" for entry in listing)
    assert missing is None


def test_session_list_reads_the_model_of_older_sessions_from_their_turns(prefix: str) -> None:
    """A session whose metadata predates the model field still lists its model."""

    store = make_store(prefix)

    async def scenario() -> Any:
        await store.record_exchange(exchange("old", [{"role": "user", "content": "u"}], "a"))
        client = redis.Redis.from_url(VALKEY_URL)
        await client.hdel(store.keys("old").meta, "model")
        await client.aclose()
        listing = await store.list_sessions()
        session = await store.get_session("old")
        await store.close()
        return listing, session

    listing, session = run(scenario())

    assert [entry["model"] for entry in listing] == ["test-model"]
    assert session["metadata"]["model"] == "test-model"


def test_session_list_filters_by_period(prefix: str) -> None:
    """Only sessions whose lifetime overlaps the period are listed."""

    store = make_store(prefix)
    spans = {
        "morning": ("2026-09-10T09:00:00+00:00", "2026-09-10T09:10:00+00:00"),
        "noon": ("2026-09-10T12:00:00+00:00", "2026-09-10T12:30:00+00:00"),
        "evening": ("2026-09-10T18:00:00+00:00", "2026-09-10T18:05:00+00:00"),
    }

    def at(hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 9, 10, hour, minute, tzinfo=UTC)

    async def scenario() -> dict[str, set[str]]:
        for session_id, (started, finished) in spans.items():
            await store.record_exchange(
                exchange(session_id, [{"role": "user", "content": "u"}], "a",
                         started_at=started, finished_at=finished)
            )

        windows = {
            "all": {},
            "midday": {"since": at(9, 5), "until": at(12, 15)},
            "after_noon": {"since": at(12, 31)},
            "before_noon": {"until": at(11)},
            "night": {"since": at(20), "until": at(23)},
        }
        found = {
            name: {entry["session_id"] for entry in await store.list_sessions(**bounds)}
            for name, bounds in windows.items()
        }
        await store.close()
        return found

    found = run(scenario())

    assert found["all"] == set(spans)
    assert found["midday"] == {"morning", "noon"}
    assert found["after_noon"] == {"evening"}
    assert found["before_noon"] == {"morning"}
    assert found["night"] == set()


def recent(minutes_ago: float) -> str:
    """Return an ISO timestamp ``minutes_ago`` before now."""

    return (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()


def test_sessions_are_indexed_by_their_latest_activity(prefix: str) -> None:
    """Each write moves its session forward in the index, never back."""

    store = make_store(prefix)

    async def scenario() -> list[tuple[bytes, float]]:
        user = [{"role": "user", "content": "u"}]
        await store.record_exchange(exchange("s", user, "a", started_at=recent(5), finished_at=recent(4)))
        await store.record_exchange(exchange("s", user, "a", started_at=recent(2), finished_at=recent(1)))
        # A late write of an older turn must not move the session back.
        await store.record_exchange(exchange("s", user, "a", started_at=recent(9), finished_at=recent(8)))
        client = redis.Redis.from_url(VALKEY_URL)
        entries = await client.zrange(store.index_key, 0, -1, withscores=True)
        await client.aclose()
        await store.close()
        return entries

    entries = run(scenario())

    assert [member for member, _score in entries] == [b"s"]
    assert abs(entries[0][1] - (datetime.now(UTC) - timedelta(minutes=1)).timestamp()) < 30


def test_session_list_reads_the_index_for_a_period(prefix: str) -> None:
    """With an index, a period listing only reads the sessions the index yields."""

    store = make_store(prefix)

    async def scenario() -> dict[str, set[str]]:
        user = [{"role": "user", "content": "u"}]
        await store.record_exchange(exchange("early", user, "a", started_at=recent(9), finished_at=recent(8)))
        await store.record_exchange(exchange("late", user, "a", started_at=recent(3), finished_at=recent(2)))
        # A session the index does not know is invisible to an indexed listing.
        await store.record_exchange(exchange("unindexed", user, "a", started_at=recent(3), finished_at=recent(2)))
        client = redis.Redis.from_url(VALKEY_URL)
        await client.zrem(store.index_key, "unindexed")
        await client.aclose()

        now = datetime.now(UTC)
        found = {
            "all": {e["session_id"] for e in await store.list_sessions()},
            "last5": {e["session_id"] for e in await store.list_sessions(since=now - timedelta(minutes=5))},
            "before_late": {
                e["session_id"]
                for e in await store.list_sessions(since=now - timedelta(minutes=9), until=now - timedelta(minutes=4))
            },
        }
        await store.close()
        return found

    found = run(scenario())

    assert found["all"] == {"early", "late"}
    assert found["last5"] == {"late"}
    assert found["before_late"] == {"early"}


def test_session_list_scans_when_there_is_no_index(prefix: str) -> None:
    """A store no indexing gateway has written to is listed by scanning."""

    store = make_store(prefix)

    async def scenario() -> set[str]:
        user = [{"role": "user", "content": "u"}]
        for session_id in ("one", "two"):
            await store.record_exchange(exchange(session_id, user, "a", started_at=recent(3), finished_at=recent(2)))
        client = redis.Redis.from_url(VALKEY_URL)
        await client.delete(store.index_key)
        await client.aclose()
        found = {e["session_id"] for e in await store.list_sessions(since=datetime.now(UTC) - timedelta(minutes=5))}
        await store.close()
        return found

    assert run(scenario()) == {"one", "two"}


def test_index_drops_sessions_older_than_the_ttl(prefix: str) -> None:
    """An entry older than the TTL is trimmed by the next write."""

    store = make_store(prefix)

    async def scenario() -> list[bytes]:
        user = [{"role": "user", "content": "u"}]
        client = redis.Redis.from_url(VALKEY_URL)
        await client.zadd(store.index_key, {"gone": (datetime.now(UTC) - timedelta(hours=1)).timestamp()})
        await store.record_exchange(exchange("fresh", user, "a", started_at=recent(2), finished_at=recent(1)))
        members = await client.zrange(store.index_key, 0, -1)
        await client.aclose()
        await store.close()
        return members

    assert run(scenario()) == [b"fresh"]


def test_legacy_record_is_served_untouched(prefix: str) -> None:
    """A pre-schema-3 record under the bare key reads as it was stored."""

    store = make_store(prefix)
    legacy = {"schema_version": 2, "metadata": {"session_id": "old"}, "messages": [], "turns": []}

    async def scenario() -> Any:
        client = redis.Redis.from_url(VALKEY_URL)
        await client.set(f"{prefix}old", orjson.dumps(legacy), ex=60)
        await client.aclose()
        session = await store.get_session("old")
        await store.close()
        return session

    assert run(scenario()) == legacy
