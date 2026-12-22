#!/usr/bin/env python3
"""Session player: step through a gateway session and see what the client changed.

The gateway stores every request of a session as the ordered list of messages
the client sent. This server reads one session over ``GET /gateway/session/{id}``,
lines every request up with the one before it, and serves a page that shows the
dialog as the model received it, with everything that went missing left in place.

For turn N the history one would expect is the history of turn N-1 plus the
model's answer to it. ``build_steps`` compares that with what really came:

    same      the message is still there
    new       the message was not expected (a client line, a tool result, a
              phrase the platform said itself)
    edited    the same line in another wording (a caller finishing a phrase)
    gone      the message was expected and is not there

Tool calls are followed by their id through the whole session, so a lost call
is a fact and not a guess from the text.

The page also lists the latest sessions of every gateway. That list is read
rarely and shared by everybody, see ``SessionLists``.

Only the standard library is used. Settings come from the environment, see
``deploy/.env.example``:

    PLAYER_GATEWAYS=prod PLAYER_PROD_URL=http://127.0.0.1:9090 PLAYER_PROD_KEY=... python main.py
"""

from __future__ import annotations

import base64
import difflib
import gzip
import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

INDEX_PATH = Path(__file__).with_name("index.html")
SCHEMA_VERSIONS = (3, 4)
DELIVERY_COMPLETE = "complete"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
GATEWAY_TIMEOUT_SEC = 60

# A gateway walks its whole session store to answer /gateway/session_list and
# stalls the calls it proxies meanwhile. So a list is kept for LIST_TTL_SEC,
# and even the refresh button does not read it again within LIST_MIN_AGE_SEC.
LIST_TTL_SEC = 300
LIST_MIN_AGE_SEC = 60
LIST_DAYS = (1, 3, 7)
LIST_PAGE_MAX = 200
LIST_FIELDS = ("session_id", "created_at", "updated_at", "turn_cnt", "message_cnt", "tools_cnt")

# How long a wrong password waits for its answer: guessing has to be slow.
WRONG_PASSWORD_DELAY_SEC = 1.0

# Two wordings of one line: how alike they must be to count as an edit. The
# model's answers resemble each other more than what a caller says does.
EDIT_RATIO = {"user": 0.6, "assistant": 0.8}
# Below this many characters a common prefix says nothing ("Да", "Да, но").
EDIT_PREFIX_CHARS = 8

# A tool call the model wrote as text instead of making it.
TEXT_CALL = re.compile(r"</?tool_call>|<function=|\[tool call", re.IGNORECASE)
# The platform appends the state of its tool executions to the system message.
LEDGER_START = '{"facts"'

CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)


# --------------------------------------------------------------------- settings


@dataclass(frozen=True)
class Gateway:
    """One gateway sessions are read from."""

    name: str
    url: str
    key: str


@dataclass(frozen=True)
class Settings:
    """What the environment says."""

    gateways: tuple[Gateway, ...]
    listen_host: str
    listen_port: int
    user: str
    password: str


def load_settings(env: dict[str, str]) -> Settings:
    """Read the settings, or stop with a message that names the variable."""

    names = [name.strip() for name in env.get("PLAYER_GATEWAYS", "").split(",") if name.strip()]
    names = list(dict.fromkeys(names))
    if not names:
        raise SystemExit("PLAYER_GATEWAYS is empty: name at least one gateway, e.g. PLAYER_GATEWAYS=prod")

    gateways = []
    for name in names:
        prefix = "PLAYER_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()
        url = env.get(f"{prefix}_URL", "").strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            raise SystemExit(f"{prefix}_URL must be the http(s) address of gateway {name!r}")
        gateways.append(Gateway(name=name, url=url, key=env.get(f"{prefix}_KEY", "").strip()))

    listen_host = env.get("PLAYER_LISTEN_HOST", "127.0.0.1").strip()
    password = env.get("PLAYER_PASSWORD", "")

    # Inside a container the server always listens on every interface; what
    # matters there is the address compose publishes, PLAYER_HOST.
    published = env.get("PLAYER_HOST", "").strip() or listen_host
    if not password and published not in LOOPBACK_HOSTS:
        raise SystemExit(
            f"PLAYER_PASSWORD is empty and the player would be open on {published}. "
            "Sessions hold callers' phones and addresses: set a password or publish on 127.0.0.1."
        )

    return Settings(
        gateways=tuple(gateways),
        listen_host=listen_host,
        listen_port=int(env.get("PLAYER_LISTEN_PORT", "8080")),
        user=env.get("PLAYER_USER", "").strip() or "player",
        password=password,
    )


# --------------------------------------------------------------------- messages


def message_text(message: dict[str, Any]) -> str:
    """Return the text of a message; parts that are not text are named."""

    content = message.get("content")
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "") if part.get("type") == "text" else f"[{part.get('type')}]"
            for part in content
            if isinstance(part, dict)
        )
    return json.dumps(content, ensure_ascii=False)


def flat(text: str) -> str:
    """Collapse whitespace: the client trims and rewraps what the model said."""

    return " ".join(text.split())


def message_calls(message: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the tool calls of a message as id, name and raw arguments."""

    calls = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        calls.append(
            {
                "id": call.get("id"),
                "name": str(function.get("name") or "?"),
                "arguments": function.get("arguments") or "",
            }
        )
    return calls


def canonical_arguments(arguments: Any) -> str:
    """Return arguments in a form that does not depend on spacing or key order."""

    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return arguments
    return json.dumps(arguments, ensure_ascii=False, sort_keys=True)


def message_key(message: dict[str, Any]) -> tuple[Any, ...]:
    """Return what makes two stored messages the same line of the dialog.

    The model's answer and the copy the client sends back are stored under
    different hashes when only empty fields or trailing spaces differ.
    """

    calls = tuple(
        (call["name"], canonical_arguments(call["arguments"])) for call in message_calls(message)
    )
    return message.get("role"), flat(message_text(message)), calls, message.get("tool_call_id")


def is_edit(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """Return whether two messages are one line in two wordings."""

    if old.get("role") != new.get("role") or old.get("role") == "tool":
        return False

    old_ids = {call["id"] for call in message_calls(old)}
    if old_ids and old_ids == {call["id"] for call in message_calls(new)}:
        return True

    before, after = flat(message_text(old)), flat(message_text(new))
    if not before or not after:
        return False

    short, long = sorted((before, after), key=len)
    if long.startswith(short) and (len(short) >= EDIT_PREFIX_CHARS or old.get("role") == "user"):
        return True
    ratio = difflib.SequenceMatcher(None, before, after, autojunk=False).ratio()
    return ratio >= EDIT_RATIO.get(str(old.get("role")), 1.0)


# --------------------------------------------------------------------- comparison


def align(old: list[tuple[Any, ...]], new: list[tuple[Any, ...]]) -> Iterator[tuple[str, int, int]]:
    """Yield (op, old index, new index) along the longest common subsequence."""

    rows, cols = len(old), len(new)
    table = [[0] * (cols + 1) for _ in range(rows + 1)]
    for i in range(rows - 1, -1, -1):
        for j in range(cols - 1, -1, -1):
            table[i][j] = (
                table[i + 1][j + 1] + 1
                if old[i] == new[j]
                else max(table[i + 1][j], table[i][j + 1])
            )

    i = j = 0
    while i < rows or j < cols:
        if i < rows and j < cols and old[i] == new[j]:
            yield "same", i, j
            i, j = i + 1, j + 1
        elif i < rows and (j == cols or table[i + 1][j] >= table[i][j + 1]):
            yield "gone", i, -1
            i += 1
        else:
            yield "new", -1, j
            j += 1


def compare_history(
    expected: list[str],
    actual: list[str],
    messages: dict[str, dict[str, Any]],
    source: dict[str, str | None],
) -> list[dict[str, Any]]:
    """Return the rows of one step: every message sent, and every one missing.

    ``source`` names the answer an assistant message repeats. An edited answer
    is paired with that answer only, never with a similar one next to it.
    """

    rows: list[dict[str, Any]] = []
    gone: list[str] = []
    fresh: list[str] = []

    def flush() -> None:
        """Pair removed lines with their new wording, keep the rest as they are."""

        left = list(gone)
        for digest in fresh:
            if messages[digest].get("role") == "assistant":
                match = source.get(digest) if source.get(digest) in left else None
            else:
                match = next((old for old in left if is_edit(messages[old], messages[digest])), None)
            if match is None:
                rows.append({"kind": "new", "message": digest})
                continue
            # Whatever was removed before the edited line stays above it.
            position = left.index(match)
            rows.extend({"kind": "gone", "message": old} for old in left[:position])
            rows.append({"kind": "edited", "message": digest, "was": match})
            del left[: position + 1]
        # What is left was removed after the last edit, or there was none. A
        # line that is gone belongs before the lines that came in its place.
        tail = len(rows)
        while tail and rows[tail - 1]["kind"] == "new" and rows[tail - 1]["message"] in fresh:
            tail -= 1
        rows[tail:tail] = [{"kind": "gone", "message": old} for old in left]
        gone.clear()
        fresh.clear()

    old_keys = [message_key(messages[digest]) for digest in expected]
    new_keys = [message_key(messages[digest]) for digest in actual]
    for op, i, j in align(old_keys, new_keys):
        if op == "same":
            flush()
            rows.append({"kind": "same", "message": actual[j]})
        elif op == "gone":
            gone.append(expected[i])
        else:
            fresh.append(actual[j])
    flush()
    return join_moved(rows, messages)


def join_moved(
    rows: list[dict[str, Any]], messages: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Join a caller's line that left one place and came back, longer, in another.

    The platform moves an unfinished phrase below the answer it interrupted.
    That is one edited line, not a loss.
    """

    joined = list(rows)
    for lost in rows:
        if lost["kind"] != "gone" or messages[lost["message"]].get("role") != "user":
            continue
        for row in joined:
            if row["kind"] == "new" and is_edit(messages[lost["message"]], messages[row["message"]]):
                row.update(kind="edited", was=lost["message"], moved=True)
                joined.remove(lost)
                break
    return joined


def split_system(digests: list[str], messages: dict[str, dict[str, Any]]) -> tuple[str | None, list[str]]:
    """Separate the leading system message from the dialog."""

    if digests and messages[digests[0]].get("role") in ("system", "developer"):
        return digests[0], digests[1:]
    return None, digests


def diff_lines(text: str) -> list[str]:
    """Split a system prompt into lines, with JSON lines spread out.

    The platform keeps its state in one long JSON line; unfolded, a change in
    it is a few short lines instead of two walls of text.
    """

    lines: list[str] = []
    for line in text.split("\n"):
        if line.startswith("{") and len(line) > 80:
            try:
                lines.extend(json.dumps(json.loads(line), ensure_ascii=False, indent=2).split("\n"))
                continue
            except ValueError:
                pass
        lines.append(line)
    return lines


def system_diff(before: str, after: str) -> list[list[str]]:
    """Return the changed lines as [sign, line]; "@" marks a skipped stretch."""

    result: list[list[str]] = []
    for line in difflib.unified_diff(diff_lines(before), diff_lines(after), lineterm="", n=1):
        if line.startswith(("---", "+++")) and len(result) < 1 and len(line) <= 4:
            continue
        if line.startswith("@@"):
            if result:
                result.append(["@", ""])
            continue
        result.append([line[0], line[1:]])
    return result


def ledger_entries(system_text: str) -> list[dict[str, Any]]:
    """Return the tool executions the platform lists in the system message."""

    start = system_text.find(LEDGER_START)
    if start < 0:
        return []
    try:
        ledger, _ = json.JSONDecoder().raw_decode(system_text, start)
    except ValueError:
        return []

    entries = []
    for block in ("operations", "read_results"):
        for entry in ledger.get(block) or []:
            if isinstance(entry, dict) and entry.get("tool"):
                entries.append(entry)
    return entries


def find_in_ledger(entries: list[dict[str, Any]], call: dict[str, Any]) -> dict[str, Any] | None:
    """Return the platform's own record of a call, matched by tool and arguments."""

    wanted = canonical_arguments(call["arguments"])
    for entry in entries:
        if entry["tool"] == call["name"] and canonical_arguments(entry.get("arguments")) == wanted:
            return {"status": entry.get("status"), "outcome": entry.get("outcome")}
    return None


# --------------------------------------------------------------------- session


def build_player(record: dict[str, Any]) -> dict[str, Any]:
    """Turn a stored session into the steps the page shows."""

    if record.get("schema_version") not in SCHEMA_VERSIONS:
        raise ValueError(f"schema_version {record.get('schema_version')!r} is not supported")

    messages: dict[str, dict[str, Any]] = record["messages"]
    turns: list[dict[str, Any]] = record["turns"]
    inputs = [split_system(turn.get("input") or [], messages) for turn in turns]
    systems = [message_text(messages[digest]) if digest else "" for digest, _ in inputs]
    ledgers = [ledger_entries(text) for text in systems]
    outputs = [messages.get(turn.get("output") or "") for turn in turns]

    # Which calls and which results every request carried.
    calls_sent = [
        {call["id"] for digest in history for call in message_calls(messages[digest])}
        for _, history in inputs
    ]
    results_sent = [
        {
            messages[digest]["tool_call_id"]: digest
            for digest in history
            if messages[digest].get("tool_call_id")
        }
        for _, history in inputs
    ]

    calls = [
        {**call, "turn": index, "discarded": is_discarded(turns[index])}
        for index, output in enumerate(outputs)
        for call in message_calls(output or {})
    ]
    for call in calls:
        follow_call(call, calls_sent, results_sent, ledgers)

    origins: dict[str, dict[str, Any]] = {}
    source: dict[str, str | None] = {}
    for index, (_, history) in enumerate(inputs):
        for digest in history:
            if messages[digest].get("role") == "assistant" and digest not in origins:
                origins[digest] = find_origin(messages[digest], index, turns, messages)
                origin_turn = origins[digest].get("turn")
                source[digest] = None if origin_turn is None else turns[origin_turn].get("output")

    steps = []
    for index, turn in enumerate(turns):
        system, history = inputs[index]
        step: dict[str, Any] = {
            "index": index,
            "system": system,
            "output": turn.get("output"),
            "discarded": is_discarded(turn),
            "tools": tool_names(record, turn),
            "calls": [call["id"] for call in calls if call["turn"] == index],
            "text_call": bool(outputs[index] and TEXT_CALL.search(message_text(outputs[index]))),
        }

        if index == 0:
            step["rows"] = [{"kind": "same", "message": digest} for digest in history]
        else:
            previous_output = turns[index - 1].get("output")
            expected = inputs[index - 1][1] + ([previous_output] if previous_output else [])
            step["rows"] = compare_history(expected, history, messages, source)
            if system != inputs[index - 1][0]:
                step["system_diff"] = system_diff(systems[index - 1], systems[index])

        for row in step["rows"]:
            describe_row(row, index, turns, messages, calls, origins)
        step["events"] = step_events(step, steps[-1] if steps else None)
        steps.append(step)

    return {
        "metadata": record["metadata"],
        "messages": messages,
        "tools": record.get("tools") or {},
        "turns": [{key: value for key, value in turn.items() if key != "input"} for turn in turns],
        "steps": steps,
        "calls": calls,
        "origins": origins,
    }


def is_discarded(turn: dict[str, Any]) -> bool:
    """Return whether the client left before the answer was complete."""

    return turn.get("delivery") != DELIVERY_COMPLETE


def tool_names(record: dict[str, Any], turn: dict[str, Any]) -> list[str]:
    """Return the names of the tools the model could call on this turn."""

    declared = (record.get("tools") or {}).get(turn.get("tools") or "") or []
    return [str((tool.get("function") or tool).get("name") or "?") for tool in declared]


def follow_call(
    call: dict[str, Any],
    calls_sent: list[set[Any]],
    results_sent: list[dict[str, str]],
    ledgers: list[list[dict[str, Any]]],
) -> None:
    """Record where a call and its result are on every later turn.

    ``states`` has one letter per turn after the call: H - the pair is in the
    history, C - the call without its result, S - only the platform's note in
    the system message, "-" - nowhere.
    """

    states = []
    for turn in range(call["turn"] + 1, len(calls_sent)):
        note = find_in_ledger(ledgers[turn], call)
        if note:
            call["ledger"] = note
        if call["id"] in results_sent[turn]:
            call["result"] = results_sent[turn][call["id"]]
        if call["id"] in calls_sent[turn]:
            states.append("H" if call["id"] in results_sent[turn] else "C")
        else:
            states.append("S" if note else "-")

    call["states"] = "".join(states)
    present = [state in "HC" for state in states]
    if not states:
        # The session ended with this call; nothing could lose it.
        call["fate"] = "last"
    elif call["discarded"] and "ledger" not in call and not any(present):
        # The client dropped the answer and never ran the call.
        call["fate"] = "discarded"
    elif not any(present):
        call["fate"] = "lost"
    elif not present[-1]:
        call["fate"] = "removed"
    elif not present[0]:
        call["fate"] = "late"
    else:
        call["fate"] = "kept"


def describe_row(
    row: dict[str, Any],
    index: int,
    turns: list[dict[str, Any]],
    messages: dict[str, dict[str, Any]],
    calls: list[dict[str, Any]],
    origins: dict[str, dict[str, Any]],
) -> None:
    """Add to a row where its message came from and what exactly is missing."""

    digest = row["message"]
    message = messages[digest]

    if row["kind"] == "gone":
        # The answer to the previous turn is always the last expected line.
        if index and digest == turns[index - 1].get("output"):
            row["answer_of"] = index - 1
            row["discarded"] = is_discarded(turns[index - 1])
        ids = {call["id"] for call in message_calls(message)}
        row["calls"] = [call["fate"] for call in calls if call["id"] in ids]
        return

    missing = origins.get(digest, {}).get("missing_calls")
    if row["kind"] != "same" and missing:
        row["without_calls"] = missing


def find_origin(
    message: dict[str, Any],
    index: int,
    turns: list[dict[str, Any]],
    messages: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Return which answer of the model an assistant message repeats, if any."""

    key = message_key(message)
    text = key[1]
    sent_ids = {call["id"] for call in message_calls(message)}
    close = None

    for turn in range(index - 1, -1, -1):
        answer = messages.get(turns[turn].get("output") or "")
        if answer is None:
            continue
        if message_key(answer) == key:
            return {"turn": turn}
        if close is None and text and is_edit(answer, message):
            missing = [call["name"] for call in message_calls(answer) if call["id"] not in sent_ids]
            close = {"turn": turn, "changed": flat(message_text(answer)) != text}
            if missing:
                close["missing_calls"] = missing

    # No answer of the model reads like this: the platform said it.
    return close or {"platform": True}


def step_events(step: dict[str, Any], previous: dict[str, Any] | None) -> list[str]:
    """Return what the turn list marks, most serious first.

    Problems start with "!"; the page jumps between those.
    """

    events = []
    # Platforms open a session with a placeholder request and start the real
    # dialog on the next one; nothing of the first history is meant to stay.
    restarted = step["index"] == 1 and all(row["kind"] != "same" for row in step["rows"])
    if restarted:
        events.append("restart")
    for row in step["rows"]:
        if row["kind"] == "gone":
            if restarted and not row["calls"]:
                continue
            fates = row["calls"]
            role_event = "answer_gone" if "answer_of" in row else "!history_gone"
            if "lost" in fates:
                events.append("!call_lost")
            elif "removed" in fates:
                events.append("!call_removed")
            elif "late" in fates or "kept" in fates:
                events.append("call_late")
            elif row.get("discarded"):
                events.append("discarded_gone")
            else:
                events.append(role_event)
        elif row["kind"] == "edited":
            events.append("edited")
        if row.get("without_calls"):
            events.append("!call_cut")
    if step["text_call"]:
        events.append("!text_call")
    if previous is not None and previous["tools"] and not step["tools"]:
        events.append("!tools_gone")
    if "system_diff" in step:
        events.append("system")
    if step["calls"]:
        events.append("call")
    return sorted(set(events), key=lambda event: (not event.startswith("!"), event))


# --------------------------------------------------------------------- gateway


class LookupFailed(Exception):
    """A session could not be read; ``status`` is what the page's caller gets."""

    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


def ask_gateway(gateway: Gateway, path: str) -> Any:
    """Read one JSON document from a gateway, None when it answers 404."""

    request = urllib.request.Request(
        f"{gateway.url}/gateway/{path}", headers={"Accept": "application/json"}
    )
    if gateway.key:
        request.add_header("Authorization", f"Bearer {gateway.key}")

    try:
        with urllib.request.urlopen(request, timeout=GATEWAY_TIMEOUT_SEC) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == HTTPStatus.NOT_FOUND:
            return None
        raise LookupFailed(HTTPStatus.BAD_GATEWAY, f"{gateway.name}: HTTP {exc.code}") from exc
    except (OSError, ValueError) as exc:
        raise LookupFailed(HTTPStatus.BAD_GATEWAY, f"{gateway.name}: {type(exc).__name__}") from exc


def find_session(gateways: tuple[Gateway, ...], session_id: str) -> tuple[str, dict[str, Any]]:
    """Look a session up in every gateway, in the given order."""

    failures = []
    for gateway in gateways:
        try:
            record = ask_gateway(gateway, f"session/{quote(session_id, safe='')}")
        except LookupFailed as exc:
            failures.append(str(exc))
            continue
        if record is not None:
            return gateway.name, record

    if failures:
        raise LookupFailed(HTTPStatus.BAD_GATEWAY, "Не удалось проверить: " + "; ".join(failures))
    raise LookupFailed(
        HTTPStatus.NOT_FOUND,
        "Сессии нет ни в одном шлюзе: " + ", ".join(gateway.name for gateway in gateways),
    )


@dataclass
class CachedList:
    """The sessions of one gateway as of ``loaded_at``."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    loaded_at: datetime | None = None
    clock: float = 0.0
    days: int = 0
    rows: list[dict[str, Any]] = field(default_factory=list)


class SessionLists:
    """Latest sessions per gateway, read once for everybody who looks."""

    def __init__(self, gateways: tuple[Gateway, ...]) -> None:
        self.gateways = {gateway.name: gateway for gateway in gateways}
        self.cached = {gateway.name: CachedList() for gateway in gateways}

    def page(
        self, name: str, *, days: int, query: str, offset: int, limit: int, refresh: bool
    ) -> dict[str, Any]:
        """Return one page of the sessions active in the last ``days``, newest first."""

        cached = self.cached[name]
        # Holding the lock while loading makes a second viewer wait for the
        # same answer instead of asking the gateway again.
        with cached.lock:
            age = time.monotonic() - cached.clock
            if (
                cached.loaded_at is None
                or cached.days < days
                or age > (LIST_MIN_AGE_SEC if refresh else LIST_TTL_SEC)
            ):
                self.load(name, cached, days)
            rows, loaded_at = cached.rows, cached.loaded_at

        since = (loaded_at - timedelta(days=days)).isoformat()
        query = query.lower()
        found = [
            row
            for row in rows
            if (row["updated_at"] or "") >= since and query in str(row["session_id"]).lower()
        ]
        return {
            "gateway": name,
            "loaded_at": loaded_at.isoformat(),
            "days": days,
            "total": len(found),
            "offset": offset,
            "rows": found[offset : offset + limit],
        }

    def load(self, name: str, cached: CachedList, days: int) -> None:
        """Read the list from the gateway; on failure the old one stays."""

        now = datetime.now(UTC)
        since_ms = int((now - timedelta(days=days)).timestamp() * 1000)
        rows = ask_gateway(self.gateways[name], f"session_list?from={since_ms}")
        if not isinstance(rows, list):
            raise LookupFailed(HTTPStatus.BAD_GATEWAY, f"{name}: списка сессий нет")
        cached.rows = [{key: row.get(key) for key in LIST_FIELDS} for row in rows]
        cached.rows.sort(key=lambda row: row["updated_at"] or "", reverse=True)
        cached.loaded_at, cached.clock, cached.days = now, time.monotonic(), days


# --------------------------------------------------------------------- server


class PlayerHandler(BaseHTTPRequestHandler):
    """Serves the page and its JSON endpoints."""

    settings: Settings
    lists: SessionLists
    server_version = "session-player"
    sys_version = ""

    def do_GET(self) -> None:
        """Route a request."""

        url = urlsplit(self.path)
        if url.path == "/health":
            self.reply(HTTPStatus.OK, b"ok", "text/plain")
            return
        if not self.authorized():
            if self.headers.get("Authorization"):
                time.sleep(WRONG_PASSWORD_DELAY_SEC)
            self.reply(
                HTTPStatus.UNAUTHORIZED,
                b"password required",
                "text/plain",
                {"WWW-Authenticate": 'Basic realm="session-player", charset="UTF-8"'},
            )
            return
        if url.path == "/":
            self.reply(HTTPStatus.OK, INDEX_PATH.read_bytes(), "text/html; charset=utf-8")
            return
        query = {name: values[0].strip() for name, values in parse_qs(url.query).items()}
        if url.path == "/api/gateways":
            names = [gateway.name for gateway in self.settings.gateways]
            self.reply_json(HTTPStatus.OK, {"gateways": names, "days": LIST_DAYS})
            return
        if url.path == "/api/sessions":
            self.session_list(query)
            return
        if url.path == "/api/session":
            self.session(query.get("id", ""), query.get("gateway", ""))
            return
        self.reply(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

    def session_list(self, query: dict[str, str]) -> None:
        """Answer with one page of a gateway's latest sessions."""

        name = query.get("gateway", "")
        try:
            days = int(query.get("days", LIST_DAYS[0]))
            offset, limit = int(query.get("offset", 0)), int(query.get("limit", 50))
        except ValueError:
            days = offset = limit = -1
        if (
            name not in self.lists.gateways
            or days not in LIST_DAYS
            or offset < 0
            or not 1 <= limit <= LIST_PAGE_MAX
        ):
            self.reply_json(HTTPStatus.BAD_REQUEST, {"error": "Неверные параметры списка"})
            return
        try:
            page = self.lists.page(
                name,
                days=days,
                query=query.get("q", ""),
                offset=offset,
                limit=limit,
                refresh=query.get("refresh") == "1",
            )
        except LookupFailed as exc:
            self.reply_json(exc.status, {"error": f"Список не загружен: {exc}"})
            return
        self.reply_json(HTTPStatus.OK, page)

    def session(self, session_id: str, preferred: str) -> None:
        """Answer with the steps of one session, looked up in ``preferred`` first."""

        if not session_id:
            self.reply_json(HTTPStatus.BAD_REQUEST, {"error": "Не указан ID сессии"})
            return
        try:
            order = sorted(self.settings.gateways, key=lambda gateway: gateway.name != preferred)
            gateway, record = find_session(tuple(order), session_id)
            player = build_player(record)
        except LookupFailed as exc:
            self.reply_json(exc.status, {"error": str(exc)})
            return
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            self.log_error("session is not readable: %s: %s", type(exc).__name__, exc)
            self.reply_json(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                {"error": f"Запись сессии не разобрана: {type(exc).__name__}: {exc}"},
            )
            return
        self.reply_json(HTTPStatus.OK, {"gateway": gateway, **player})

    def authorized(self) -> bool:
        """Check the Basic credentials when a password is set."""

        if not self.settings.password:
            return True
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            given = base64.b64decode(token, validate=True)
        except ValueError:
            return False
        wanted = f"{self.settings.user}:{self.settings.password}".encode()
        return hmac.compare_digest(given, wanted)

    def reply_json(self, status: HTTPStatus, value: Any) -> None:
        """Answer with JSON."""

        body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        self.reply(status, body, "application/json; charset=utf-8")

    def reply(
        self, status: HTTPStatus, body: bytes, content_type: str, headers: dict[str, str] | None = None
    ) -> None:
        """Send a whole response, compressed when that is worth it."""

        self.send_response(status)
        if len(body) > 1024 and "gzip" in self.headers.get("Accept-Encoding", ""):
            body = gzip.compress(body, compresslevel=5)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        """Log real requests only; the health probe comes every few seconds."""

        if self.path != "/health":
            super().log_request(code, size)


def main() -> None:
    """Start the server."""

    settings = load_settings(dict(os.environ))
    PlayerHandler.settings = settings
    PlayerHandler.lists = SessionLists(settings.gateways)
    server = ThreadingHTTPServer((settings.listen_host, settings.listen_port), PlayerHandler)
    server.daemon_threads = True
    print(
        f"session-player on http://{settings.listen_host}:{settings.listen_port}, "
        f"gateways: {', '.join(f'{g.name}={g.url}' for g in settings.gateways)}, "
        f"password: {'on' if settings.password else 'off'}",
        file=sys.stderr,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
