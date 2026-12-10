"""Integration: scheduled regression runs (the scheduler's tick is called directly)."""

from datetime import datetime

import pytest
from conftest import prepare_run

from app.services import scheduler


@pytest.mark.parametrize(
    ("spec", "after", "want"),
    [
        ({"frequency": "DAILY", "time": "06:30", "days": [], "every_hours": 1}, datetime(2026, 12, 9, 5, 0), datetime(2026, 12, 9, 6, 30)),
        (
            {"frequency": "DAILY", "time": "06:30", "days": [], "every_hours": 1},
            datetime(2026, 12, 9, 6, 30),
            datetime(2026, 12, 10, 6, 30),
        ),
        (
            {"frequency": "WEEKLY", "time": "08:00", "days": ["MON", "FRI"], "every_hours": 1},
            datetime(2026, 12, 9, 9, 0),
            datetime(2026, 12, 11, 8, 0),
        ),
        (
            {"frequency": "HOURLY", "time": "00:15", "days": [], "every_hours": 4},
            datetime(2026, 12, 9, 9, 20),
            datetime(2026, 12, 9, 13, 15),
        ),
    ],
)
def test_next_run_times(spec, after, want):
    assert scheduler.next_run(spec, after) == want


def test_schedule_validation_and_a_due_run(client):
    rid, _ = prepare_run(client)
    bad = [{"frequency": "MONTHLY"}, {"time": "25:00"}, {"frequency": "WEEKLY", "days": []}, {"frequency": "HOURLY", "every_hours": 30}]
    for b in bad:
        assert client.put(f"/api/runs/{rid}/schedule", json=b).status_code == 400, b
    v = client.put(f"/api/runs/{rid}/schedule", json={"frequency": "DAILY", "time": "06:00"}).json()
    assert (
        v["schedule"]["enabled"] and v["schedule"]["next_run_at"] and [u["alias"] for u in v["uploaded"]]
    )  # uploaded files are used as they are
    # the slot comes: tick runs it (in this thread), records the result and moves to the next slot
    due = datetime.fromisoformat(v["schedule"]["next_run_at"])
    assert scheduler.tick(due, background=False) == [rid]
    s = client.get(f"/api/runs/{rid}/schedule").json()["schedule"]
    h = s["history"][0]
    assert s["last_result"] == "FAIL" and h["execution"] and h["summary"]["FAIL"] > 0  # the sample target has defects
    assert datetime.fromisoformat(s["next_run_at"]) > due
    assert scheduler.tick(due, background=False) == []  # the same slot runs once
    # the next slot reuses identical results (nothing changed) and is compared with the previous run
    nxt = datetime.fromisoformat(s["next_run_at"])
    scheduler.tick(nxt, background=False)
    h2 = client.get(f"/api/runs/{rid}/schedule").json()["schedule"]["history"][0]
    assert h2["execution"] == h["execution"] or h2.get("compared_with") == h["execution"]
    # drafts only: nothing was posted
    assert all(d["status"] != "POSTED" for d in client.get(f"/api/runs/{rid}/defects").json())
    # disabled: never due
    client.put(f"/api/runs/{rid}/schedule", json={"frequency": "DAILY", "time": "06:00", "enabled": False})
    assert scheduler.tick(datetime(2030, 1, 1), background=False) == []
    client.delete(f"/api/runs/{rid}/schedule")
    assert client.get(f"/api/runs/{rid}/schedule").json()["schedule"] is None
