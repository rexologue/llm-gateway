#!/usr/bin/env python3
"""Fill the sessions-by-time index from the sessions already stored.

A gateway that indexes sessions adds each one to ``{prefix}index`` when it
writes a turn. Sessions written before that gateway ran are not there, so a
period listing would miss them; this script adds them once, from the
``updated_at`` of their ``:meta``.

It never moves an entry back (``ZADD GT``), so it is safe to run while
gateways write, before or after they switch to an indexing image, and as often
as needed: run it once before the switch and once right after, to catch the
sessions the old gateway updated in between.

It reads the gateway's own settings, so it runs from the gateway's image with
its .env, next to the gateway:

    docker run --rm --env-file deploy/gateway/.env \\
        --add-host host.docker.internal:host-gateway \\
        -v "$PWD/misc/index_sessions.py:/index_sessions.py:ro" \\
        --entrypoint python llm-gateway:<tag> /index_sessions.py

    GATEWAY_VALKEY_URL                Valkey of the gateway; sessions live in DB 1
    GATEWAY_SESSION_STORE_KEY_PREFIX  key prefix of the session store
    GATEWAY_SESSION_STORE_TTL         seconds; older entries are not indexed
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import UTC, datetime
from urllib.parse import urlsplit, urlunsplit

import redis

SESSION_STORE_DB = 1
META_SUFFIX = "}:meta"


class Progress:
    """One stage's progress line: done/total, rate and ETA, redrawn in place."""

    def __init__(self, desc: str, total: int | None, *, interval_sec: float = 1.0) -> None:
        self.desc = desc
        self.total = total
        self.done = 0
        self.started = time.monotonic()
        self.shown = 0.0
        self.interval_sec = interval_sec

    def update(self, count: int) -> None:
        self.done += count
        now = time.monotonic()
        if now - self.shown >= self.interval_sec:
            self.shown = now
            self._draw(final=False)

    def close(self) -> None:
        self._draw(final=True)

    def _draw(self, *, final: bool) -> None:
        elapsed = max(time.monotonic() - self.started, 1e-9)
        rate = self.done / elapsed
        if self.total:
            eta = (self.total - self.done) / rate if rate else float("inf")
            line = (f"{self.desc}: {self.done}/{self.total} "
                    f"({100 * self.done / self.total:.0f}%), {rate:.0f}/s, ETA {eta:.0f}s")
        else:
            line = f"{self.desc}: {self.done}, {rate:.0f}/s, {elapsed:.0f}s"
        print(f"\r{line}", end="\n" if final else "", file=sys.stderr, flush=True)


def session_store_url(url: str) -> str:
    """Return the gateway's Valkey URL pointed at the session store DB."""

    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, f"/{SESSION_STORE_DB}", parts.query, parts.fragment))


def parse_epoch(iso_timestamp: bytes | None) -> float | None:
    """Return epoch seconds of an ISO-8601 timestamp, or None."""

    if not iso_timestamp:
        return None

    try:
        moment = datetime.fromisoformat(iso_timestamp.decode("utf-8"))
    except ValueError:
        return None

    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)

    return moment.timestamp()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--batch", type=int, default=500, help="sessions per round trip")
    parser.add_argument("--dry-run", action="store_true", help="count, write nothing")
    args = parser.parse_args()

    url = os.environ.get("GATEWAY_VALKEY_URL", "")
    prefix = os.environ.get("GATEWAY_SESSION_STORE_KEY_PREFIX", "")
    ttl_sec = int(os.environ.get("GATEWAY_SESSION_STORE_TTL", "0") or 0)

    if not url or not prefix or ttl_sec <= 0:
        print("GATEWAY_VALKEY_URL, GATEWAY_SESSION_STORE_KEY_PREFIX and "
              "GATEWAY_SESSION_STORE_TTL must be set", file=sys.stderr)
        return 2

    client = redis.Redis.from_url(session_store_url(url))
    index_key = f"{prefix}index"
    print(f"prefix {prefix!r}, index {index_key!r}, TTL {ttl_sec}s", file=sys.stderr)

    progress = Progress("scan :meta keys", None)
    session_ids: list[str] = []
    seen: set[str] = set()
    for key in client.scan_iter(match=f"{prefix}{{*}}:meta", count=1000):
        text = key.decode("utf-8")
        session_id = text[len(prefix) + 1 : -len(META_SUFFIX)]
        if session_id not in seen:
            seen.add(session_id)
            session_ids.append(session_id)
        progress.update(1)
    progress.close()

    oldest = time.time() - ttl_sec
    indexed = skipped = 0
    progress = Progress("index sessions", len(session_ids))

    for start in range(0, len(session_ids), args.batch):
        batch = session_ids[start : start + args.batch]

        read = client.pipeline(transaction=False)
        for session_id in batch:
            read.hget(f"{prefix}{{{session_id}}}:meta", "updated_at")
        stamps = read.execute()

        mapping = {}
        for session_id, stamp in zip(batch, stamps):
            score = parse_epoch(stamp)
            if score is None or score < oldest:
                skipped += 1
                continue
            mapping[session_id] = score

        if mapping and not args.dry_run:
            client.zadd(index_key, mapping, gt=True)
        indexed += len(mapping)
        progress.update(len(batch))

    progress.close()

    if not args.dry_run:
        write = client.pipeline(transaction=True)
        write.zremrangebyscore(index_key, "-inf", oldest)
        write.expire(index_key, ttl_sec)
        write.zcard(index_key)
        size = write.execute()[-1]
    else:
        size = client.zcard(index_key)

    print(f"indexed {indexed}, skipped {skipped} (no or expired updated_at), "
          f"index now holds {size}{' (dry run)' if args.dry_run else ''}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
