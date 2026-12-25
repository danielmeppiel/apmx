"""Append-only record of the subagents one attempt's main agent started."""

import hashlib
import json
import os
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

DIRECTORY = "subagents"
EVENTS = "events.jsonl"
BRIEFS = "briefs"


def _append(path: Path, raw: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("ab") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


class SubagentLog:
    """One durable line per event and each brief once; only counts and who works stay in memory.

    Nothing is created for an attempt without subagents. A line is on disk before
    the next event is read, so an interrupted attempt keeps what it recorded.
    """

    def __init__(self, run_directory: Path) -> None:
        self.root = run_directory / DIRECTORY
        self.events: Counter[str] = Counter()
        self.working: set[str] = set()
        self._digest = hashlib.sha256()

    def record(self, event: str, **facts: object) -> None:
        line = {"event": event, "at": datetime.now(UTC).isoformat(timespec="seconds"), **facts}
        raw = (json.dumps(line, ensure_ascii=True) + "\n").encode("ascii")
        _append(self.root / EVENTS, raw)
        self._digest.update(raw)
        self.events[event] += 1
        if event == "started":
            self.working.add(facts["agent"])
        elif event in ("completed", "failed", "cancelled"):
            self.working.discard(facts["agent"])

    def brief(self, text: str) -> str:
        raw = text.encode("utf-8", errors="surrogatepass")
        digest = hashlib.sha256(raw).hexdigest()
        path = self.root / BRIEFS / digest
        if not path.exists():
            _append(path, raw)
        return digest

    def summary(self) -> dict | None:
        """What record.json keeps: event counts and the digest of the event file."""
        if not self.events:
            return None
        return {"events": dict(self.events), "sha256": self._digest.hexdigest()}
