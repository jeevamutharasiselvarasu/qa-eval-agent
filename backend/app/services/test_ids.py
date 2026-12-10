"""Stable test-case IDs: the same check keeps its ID when the test pack is rebuilt (after a new SQL version, new
files, a new contract ...), so selections, results of earlier runs and run-to-run comparisons keep pointing at the
same test. A retired ID is never given to a different check. The map lives on the run: {signature: id}."""

from __future__ import annotations

import re

from ..core.common import sha256_obj
from ..models import QARun, TestCase

_ID = re.compile(r"^TC-(.+)-(\d+)$")


def _key(group: str, validation: dict) -> str:
    return f"{group}:{sha256_obj(validation)[:20]}"


class IdAllocator:
    def __init__(self, run: QARun, existing: list[TestCase]):
        self.run = run
        self.map: dict[str, str] = dict(run.test_ids or {})
        for t in existing:  # packs built before IDs were stable: keep the IDs they have
            m = _ID.match(t.id)
            if m:
                self.map.setdefault(_key(m.group(1), t.validation or {}), t.id)
        self.top: dict[str, int] = {}
        for tid in self.map.values():
            m = _ID.match(tid)
            if m:
                self.top[m.group(1)] = max(self.top.get(m.group(1), 0), int(m.group(2)))
        self.issued: set[str] = set()

    def id_for(self, group: str, validation: dict) -> str:
        key, i = _key(group, validation), 1
        while key in self.map and self.map[key] in self.issued:  # the same check twice in one pack (rare)
            i += 1
            key = f"{_key(group, validation)}#{i}"
        tid = self.map.get(key)
        if not tid:
            n = self.top[group] = self.top.get(group, 0) + 1
            tid = self.map[key] = f"TC-{group}-{n:02d}"
        self.issued.add(tid)
        return tid

    def save(self) -> None:
        self.run.test_ids = dict(self.map)
