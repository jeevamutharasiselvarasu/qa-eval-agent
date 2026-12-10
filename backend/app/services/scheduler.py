"""Scheduled regression runs: a run's selected tests run again on a schedule (hourly, daily or weekly).

Each due run: files that came from Azure Blob / ADLS are read again from their storage path (uploaded files are used
as they are: upload new ones, or point the run at storage paths), the test pack is rebuilt when the inputs changed,
the selected tests run, a report is created and the result is compared with the previous run. Defects are drafted
as after any run, never posted. A run that is already executing is skipped for that slot.

The scheduler is a background thread in the app process (one app process per database). It can be switched off
with QA_SCHEDULER=off; `tick()` is what it calls every 30 seconds.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.common import audit, sha256_file
from ..models import Dataset, Execution, QARun, Schedule, utcnow

log = logging.getLogger("qa_agent.scheduler")
FREQUENCIES = ("HOURLY", "DAILY", "WEEKLY")
DAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
_running: set[str] = set()
_lock = threading.Lock()


class ScheduleError(ValueError):
    pass


def validate(body: dict) -> dict:
    f = str(body.get("frequency") or "DAILY").upper()
    if f not in FREQUENCIES:
        raise ScheduleError("frequency must be HOURLY, DAILY or WEEKLY")
    t = str(body.get("time") or "06:00")
    try:
        hh, mm = (int(x) for x in t.split(":"))
        assert 0 <= hh < 24 and 0 <= mm < 60
    except (ValueError, AssertionError) as e:
        raise ScheduleError("time must be HH:MM (24-hour, the server's local time)") from e
    days = [str(d).upper()[:3] for d in body.get("days") or []]
    if f == "WEEKLY" and (not days or any(d not in DAYS for d in days)):
        raise ScheduleError("choose at least one weekday (MON..SUN) for a weekly schedule")
    every = int(body.get("every_hours") or 1)
    if f == "HOURLY" and not 1 <= every <= 24:
        raise ScheduleError("every_hours must be between 1 and 24")
    return {"frequency": f, "time": f"{hh:02d}:{mm:02d}", "days": days, "every_hours": every, "enabled": bool(body.get("enabled", True))}


def next_run(s: dict, after: datetime) -> datetime:
    """The next due time strictly after `after` (naive local time)."""
    hh, mm = (int(x) for x in s["time"].split(":"))
    if s["frequency"] == "HOURLY":
        base = after.replace(minute=mm, second=0, microsecond=0)
        while base <= after:
            base += timedelta(hours=s["every_hours"])
        return base
    cand = after.replace(hour=hh, minute=mm, second=0, microsecond=0)
    for _ in range(9):
        if cand > after and (s["frequency"] == "DAILY" or DAYS[cand.weekday()] in s["days"]):
            return cand
        cand += timedelta(days=1)
    return cand


def save(db: Session, run: QARun, body: dict, actor: str) -> Schedule:
    v = validate(body)
    sch = db.scalars(select(Schedule).where(Schedule.run_id == run.id)).first()
    if sch is None:
        sch = Schedule(run_id=run.id, created_by=actor, history=[])
        db.add(sch)
    for k, x in v.items():
        setattr(sch, k, x)
    sch.next_run_at = next_run(v, datetime.now()) if v["enabled"] else None
    audit(db, actor, "SCHEDULE_SAVED", run.id, "QA_RUN", run.id, **{k: str(x) for k, x in v.items()})
    return sch


def reload_from_storage(db: Session, run: QARun, d: Dataset, actor: str) -> tuple[bool, Dataset]:
    """Read a dataset again from its Blob / ADLS path. Returns (unchanged, dataset). Raises blob.BlobError / WorkflowError."""
    from ..config import get_settings
    from . import blob
    from . import runs as run_svc

    if (d.source_uri or "").startswith("sql://"):  # a database table / query: read it again
        from . import dbconn

        spec = (d.parse_info or {}).get("sql") or {}
        tmp, _, _ = dbconn.snapshot(db, spec, get_settings().storage_dir)
        same = sha256_file(tmp) == d.fingerprint
        tmp.unlink(missing_ok=True)
        if same:
            return True, d
        role, alias, label, feeds, old_id = d.role, d.alias, d.label, d.feeds_target, d.id
        if role == "SOURCE":
            db.delete(d)
            db.flush()
        new = dbconn.add_dataset(db, run, role, spec, actor, label, alias if role == "SOURCE" else "")
        new.feeds_target = feeds
        audit(db, actor, "DATASET_RELOADED", run.id, "DATASET", new.id, previous=old_id, uri=d.source_uri)
        db.flush()
        return False, new
    opts = dict((d.parse_info or {}).get("options") or ({"sheet_name": d.sheet_name} if d.sheet_name else {}))
    tmp, name, ref, listing = blob.fetch(d.source_uri, get_settings().storage_dir, opts)
    if sha256_file(tmp) == d.fingerprint:
        tmp.unlink(missing_ok=True)
        return True, d
    role, alias, label, feeds, old_id = d.role, d.alias, d.label, d.feeds_target, d.id
    if role == "SOURCE":  # same alias, so the SQL and the rules keep working
        db.delete(d)
        db.flush()
    new = run_svc.upload_dataset(db, run, tmp, name, role, actor, label, alias if role == "SOURCE" else "", opts, ref.uri)
    new.feeds_target = feeds
    audit(db, actor, "DATASET_RELOADED", run.id, "DATASET", new.id, previous=old_id, uri=ref.uri, files=len(listing["files"]))
    db.flush()
    return False, new


def _refresh_inputs(db: Session, run: QARun, actor: str) -> list[str]:
    """Reload storage-backed files and keep the derived artifacts current. Returns notes."""
    from ..models import ColumnMapping
    from . import runs as run_svc

    notes, changed = [], False
    for d in list(db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role.in_(("SOURCE", "TARGET"))))):
        if not d.source_uri:
            continue
        try:
            same, _ = reload_from_storage(db, run, d, actor)
            notes.append(f"{d.alias}: {'no change' if same else 'new data'} at {d.source_uri}")
            changed |= not same
        except Exception as e:  # noqa: BLE001 - keep the previous version and say so
            db.rollback()
            notes.append(f"{d.alias}: could not be read again ({str(e)[:160]}); the previous version is used")
    if changed:
        run_svc.profile_all(db, run, actor)
        if run.mode == "STANDALONE":
            from . import standalone

            standalone.after_data_change(db, run, actor)
        elif db.scalars(select(ColumnMapping).where(ColumnMapping.run_id == run.id)).first():
            from . import target_spec

            target_spec.refresh(db, run, actor)
            target_spec.sync_sql(db, run, actor)
    if (run.mode or "JIRA") != "STANDALONE":
        from . import testpack

        if testpack.status(db, run).get("stale"):
            testpack.build(db, run, actor)
            notes.append("test pack rebuilt for the new inputs")
    return notes


def run_now(run_id: str, actor: str, wait_s: float = 900.0) -> dict:
    """One scheduled run of a QA run, in its own sessions. Returns the history entry."""
    from ..db import session_scope
    from . import retest, testpack

    with _lock:
        if run_id in _running:
            return {"at": utcnow().isoformat(), "result": "SKIPPED", "notes": ["the previous scheduled run is still going"]}
        _running.add(run_id)
    entry: dict = {"at": utcnow().isoformat(), "by": actor, "notes": []}
    try:
        with session_scope() as db:
            run = db.get(QARun, run_id)
            if run is None:
                return {**entry, "result": "ERROR", "notes": ["the run no longer exists"]}
            if db.scalars(select(Execution).where(Execution.run_id == run.id, Execution.status.in_(("QUEUED", "RUNNING")))).first():
                return {**entry, "result": "SKIPPED", "notes": ["an execution was already running"]}
            entry["notes"] += _refresh_inputs(db, run, actor)
            execs = testpack.start_validation(db, run, actor, force=False)
            ids = [e.id for e in execs]
        deadline = time.time() + wait_s
        while time.time() < deadline:
            with session_scope() as db:
                exs = [db.get(Execution, i) for i in ids]
                if all(e and e.status not in ("QUEUED", "RUNNING") for e in exs):
                    break
            time.sleep(1.0)
        with session_scope() as db:
            run = db.get(QARun, run_id)
            ex = db.get(Execution, ids[0])
            entry.update(
                execution=ex.id, status=ex.status, summary={k: (ex.summary or {}).get(k, 0) for k in ("PASS", "FAIL", "ERROR", "BLOCKED")}
            )
            cmp = retest.compare(db, run, ex.id)
            if cmp.get("base"):
                entry["compared_with"] = cmp["base"]
                entry["changes"] = {k: cmp["counts"][k] for k in ("fixed", "still_failing", "new_failures")}
            entry["result"] = "FAIL" if (ex.summary or {}).get("FAIL") else ex.status
        return entry
    except Exception as e:  # noqa: BLE001 - recorded on the schedule; the next slot tries again
        log.exception("Scheduled run of %s failed", run_id)
        return {**entry, "result": "ERROR", "notes": [*entry["notes"], str(e)[:300]]}
    finally:
        with _lock:
            _running.discard(run_id)


def _record(run_id: str, entry: dict) -> None:
    from ..db import session_scope

    with session_scope() as db:
        sch = db.scalars(select(Schedule).where(Schedule.run_id == run_id)).first()
        if sch is None:
            return
        sch.last_run_at = utcnow()
        sch.last_result = entry.get("result")
        sch.last_execution_id = entry.get("execution")
        sch.history = ([entry] + list(sch.history or []))[:20]
        audit(db, "scheduler", "SCHEDULED_RUN", run_id, "QA_RUN", run_id, result=entry.get("result"), execution=entry.get("execution"))


def tick(now: datetime | None = None, background: bool = True) -> list[str]:
    """Start every schedule that is due (advancing its next time first, so a slot runs once). Returns run ids."""
    from ..db import session_scope

    now = now or datetime.now()
    due: list[tuple[str, str]] = []
    with session_scope() as db:
        for sch in db.scalars(select(Schedule).where(Schedule.enabled.is_(True))):
            if sch.next_run_at and sch.next_run_at <= now:
                due.append((sch.run_id, sch.created_by))
                sch.next_run_at = next_run(
                    {"frequency": sch.frequency, "time": sch.time, "days": sch.days or [], "every_hours": sch.every_hours}, now
                )

    def job(rid, by):
        _record(rid, run_now(rid, f"scheduler ({by})"))

    for rid, by in due:
        if background:
            threading.Thread(target=job, args=(rid, by), daemon=True, name=f"schedule-{rid}").start()
        else:
            job(rid, by)
    return [r for r, _ in due]


_thread: threading.Thread | None = None
_stop = threading.Event()


def start_background() -> None:
    global _thread
    if os.getenv("QA_SCHEDULER", "on").lower() in ("off", "0", "false", "no") or (_thread and _thread.is_alive()):
        return
    _stop.clear()

    def loop():
        while not _stop.wait(30):
            try:
                tick()
            except Exception:  # noqa: BLE001 - keep the scheduler alive
                log.exception("Scheduler tick failed")

    _thread = threading.Thread(target=loop, daemon=True, name="qa-scheduler")
    _thread.start()


def stop_background() -> None:
    _stop.set()
