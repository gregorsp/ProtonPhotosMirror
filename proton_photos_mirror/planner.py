"""Delta-Planung: Was fehlt, was ist neu, was ist verschwunden?"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .db import Database
from .timeline import CompanionRef, PhotoRecord


@dataclass(frozen=True)
class TrashedPhoto:
    uid: str
    name: str
    relpath: str


@dataclass
class Plan:
    pending: list[PhotoRecord] = field(default_factory=list)
    companions: list[CompanionRef] = field(default_factory=list)
    changed: list[PhotoRecord] = field(default_factory=list)
    trashed: list[TrashedPhoto] = field(default_factory=list)
    total_remote: int = 0
    present_ok: int = 0
    excluded: int = 0

    @property
    def pending_bytes(self) -> int:
        return sum(max(0, record.size) for record in self.pending)

    @property
    def pending_count(self) -> int:
        return len(self.pending) + len(self.companions)

    @property
    def download_count(self) -> int:
        return len(self.pending)

    @property
    def already_present(self) -> int:
        return self.present_ok

    def summary(self) -> str:
        parts = [
            f"{self.total_remote} in der Cloud",
            f"{self.present_ok} bereits vorhanden",
            f"{len(self.pending)} neu",
        ]
        if self.companions:
            parts.append(f"{len(self.companions)} Live-Videos")
        if self.changed:
            parts.append(f"{len(self.changed)} geändert")
        if self.trashed:
            parts.append(f"{len(self.trashed)} verschwunden")
        return " · ".join(parts)


def _local_file_ok(target: Path, row) -> bool:  # type: ignore[no-untyped-def]
    relpath = row["local_relpath"]
    if not relpath:
        return False
    path = target / relpath
    try:
        if not path.is_file():
            return False
        expected = int(row["size"] or 0)
        if expected <= 0:
            return True
        return path.stat().st_size == expected
    except OSError:
        return False


def build_plan(records: list[PhotoRecord], db: Database, target: Path, config: Config) -> Plan:
    """Vergleicht Cloud-Timeline, Datenbank und Platte."""
    present = db.present_map()
    known = db.known_uids()
    remote_uids = {record.uid for record in records}
    plan = Plan(total_remote=len(records))

    companion_uids: set[str] = set()

    for record in records:
        if not config.include_videos and record.is_video:
            plan.excluded += 1
            continue

        row = present.get(record.uid)
        if row is None:
            plan.pending.append(record)
        else:
            local_ok = _local_file_ok(target, row)
            if row["state"] == "changed" and local_ok:
                plan.present_ok += 1
            elif not local_ok:
                plan.pending.append(record)
            elif record.size and int(row["size"] or 0) and record.size != int(row["size"]):
                plan.changed.append(record)
                plan.present_ok += 1
            else:
                plan.present_ok += 1

        if config.include_live_videos and record.related_uids:
            for companion_uid in record.related_uids:
                if companion_uid in companion_uids:
                    continue
                if companion_uid in present:
                    continue
                companion_uids.add(companion_uid)
                plan.companions.append(
                    CompanionRef(uid=companion_uid, parent_uid=record.uid, month=record.month)
                )

    for uid, row in present.items():
        if uid in remote_uids:
            continue
        relpath = row["local_relpath"]
        if not relpath:
            continue
        plan.trashed.append(TrashedPhoto(uid=uid, name=row["name"] or uid, relpath=relpath))

    plan.trashed.sort(key=lambda item: item.relpath)
    return plan
