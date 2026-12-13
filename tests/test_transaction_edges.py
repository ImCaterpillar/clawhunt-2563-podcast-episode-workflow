"""PostgreSQL integration tests. Run through the private run_proof.py cluster."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event, local
from uuid import uuid4

import pytest
import sqlalchemy as sa

from episode_flow import Site

if __package__:
    from .test_episode_flow import FUTURE, NOW, REASONS, rig
else:
    from test_episode_flow import FUTURE, NOW, REASONS, rig


def _scheduled(rig, **values):
    return rig.add("scheduled", production_stage=None, **values)


def test_due_cursor_skips_denied_first_row_and_keeps_tick_cutoff(rig, monkeypatch):
    # Ensure the future row sorts after the 100th candidate on every run.
    ids = sorted(_scheduled(rig) for _ in range(104))
    denied, future = ids[0], ids[-1]
    expected = ids[1:-1]
    with rig.engine.begin() as db:
        db.execute(rig.episode.update().where(rig.episode.c.id == future).values(scheduled_at=FUTURE))
    excluded = [
        _scheduled(rig, site=Site(rig.site.org_id, uuid4())),
        _scheduled(rig, site=Site(uuid4(), rig.site.site_id)),
        _scheduled(rig, deleted_at=NOW),
    ]
    calls = []

    def gate(db, episode_id):
        calls.append(episode_id)
        if episode_id == denied:
            # The clock advances while the batch is running. Its cutoff must not.
            rig.clock = FUTURE
            return {"passed": False, "reasons": REASONS}
        return {"passed": True, "reasons": []}

    with monkeypatch.context() as patch:
        patch.setattr(rig.flow, "check_publish_gate", gate)
        result = rig.flow.publish_due(rig.site, rig.system)
    assert result["published"] == expected
    assert calls == ids[:-1]
    rejection, = result["blocked"]
    assert (rejection["episode_id"], rejection["status_code"], rejection["reasons"]) == (denied, 422, REASONS)
    with rig.engine.connect() as db:
        activity = db.execute(sa.select(rig.history.c.episode_id, rig.history.c.action,
                                        rig.history.c.actor_id).where(
            rig.history.c.episode_id.in_(ids + excluded))).all()
        states = dict(db.execute(sa.select(rig.episode.c.id, rig.episode.c.status).where(
            rig.episode.c.id.in_(ids + excluded))).all())
    assert len(activity) == len(expected) == 102
    assert set(activity) == {(i, "scheduled_publish", rig.system) for i in expected}
    assert all(states[i] == "published" for i in expected)
    assert all(states[i] == "scheduled" for i in [denied, future, *excluded])
    assert rig.flow.publish_due(rig.site, rig.system) == {"published": [denied, future], "blocked": []}
    assert rig.gate_calls == [denied, future]
    assert rig.flow.publish_due(rig.site, rig.system) == {"published": [], "blocked": []}
    assert all(len(rig.logs(i)) == 1 for i in (denied, future))
    assert all(not rig.logs(i) for i in excluded)


def test_cancel_after_scan_during_slow_gate_is_not_published(rig, monkeypatch):
    first, cancelled = sorted([_scheduled(rig), _scheduled(rig)])
    inside_gate, release = Event(), Event()

    def wait_at_first_gate(db, episode_id):
        if episode_id == first:
            inside_gate.set()
            assert release.wait(timeout=12)
        return rig.check_publish_gate(db, episode_id)

    monkeypatch.setattr(rig.flow, "check_publish_gate", wait_at_first_gate)
    with ThreadPoolExecutor(max_workers=2) as pool:
        tick = pool.submit(rig.flow.publish_due, rig.site, rig.system)
        try:
            assert inside_gate.wait(timeout=5)
            cancel = pool.submit(rig.flow.transition, rig.actor, cancelled, "cancel_schedule", "取消本期排期")
            assert cancel.result(timeout=5)["status"] == "ready"
        finally:
            release.set()
        assert tick.result(timeout=5) == {"published": [first], "blocked": []}

    assert rig.gate_calls == [first]
    event, = rig.logs(cancelled)
    assert (event["action"], event["actor_id"]) == ("cancel_schedule", rig.actor.id)
    after = rig.read(cancelled)
    assert (after["status"], after["scheduled_at"], after["published_at"]) == ("ready", None, None)
    assert rig.flow.publish_due(rig.site, rig.system) == {"published": [], "blocked": []}


def test_scheduler_skips_uncommitted_cancellation_of_same_episode(rig):
    episode_id = _scheduled(rig)
    before_commit, release = Event(), Event()
    worker = local()

    def pause_cancelling_transaction(connection):
        if getattr(worker, "cancelling", False):
            before_commit.set()
            assert release.wait(timeout=12)

    def cancel_schedule():
        worker.cancelling = True
        try:
            return rig.flow.transition(rig.actor, episode_id, "cancel_schedule", "取消定时发布")
        finally:
            worker.cancelling = False

    # Pause at SQLAlchemy's commit event, after the UPDATE and INSERT but before
    # PostgreSQL releases the row lock. Other threads do not pause on commit.
    sa.event.listen(rig.engine, "commit", pause_cancelling_transaction)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            cancel = pool.submit(cancel_schedule)
            try:
                assert before_commit.wait(timeout=5)
                assert rig.read(episode_id)["status"] == "scheduled"
                tick = pool.submit(rig.flow.publish_due, rig.site, rig.system)
                assert tick.result(timeout=5) == {"published": [], "blocked": []}
            finally:
                release.set()
            assert cancel.result(timeout=5)["status"] == "ready"
    finally:
        sa.event.remove(rig.engine, "commit", pause_cancelling_transaction)
    assert rig.flow.publish_due(rig.site, rig.system) == {"published": [], "blocked": []}
    assert rig.gate_calls == []
    event, = rig.logs(episode_id)
    assert (event["action"], event["to_status"]) == ("cancel_schedule", "ready")
    assert rig.read(episode_id)["scheduled_at"] is None


@pytest.mark.parametrize(("start", "action", "target"), [
    ("draft", "stage_change", "draft"),
    ("guest_confirming", "guest_confirmed", "ready"),
    ("guest_confirming", "guest_requested_changes", "draft"),
])
def test_host_transaction_rollback_undoes_episode_and_history(rig, start, action, target):
    episode_id = rig.add(start, production_stage="recording" if start == "draft" else None)
    original = dict(rig.read(episode_id))
    with pytest.raises(RuntimeError, match="host write aborted"):
        with rig.engine.begin() as db:
            if action == "stage_change":
                assert rig.flow.update_draft_stage(db, rig.actor, episode_id, "editing", "剪辑开始")
            else:
                rig.flow.record_guest_outcome(db, rig.site, episode_id, rig.system, action, "嘉宾确认任务")
            pending = db.execute(sa.select(rig.episode).where(
                rig.episode.c.id == episode_id)).mappings().one()
            assert pending["status"] == target
            if action == "stage_change":
                assert pending["production_stage"] == "editing"
            pending_log = db.execute(sa.select(rig.history).where(
                rig.history.c.episode_id == episode_id)).mappings().one()
            assert (pending_log["from_status"], pending_log["action"], pending_log["to_status"]) == (
                start, action, target)
            # A different transaction still sees neither of the uncommitted writes.
            assert dict(rig.read(episode_id)) == original and rig.logs(episode_id) == []
            raise RuntimeError("host write aborted")
    assert dict(rig.read(episode_id)) == original
    assert rig.logs(episode_id) == []
    assert rig.gate_calls == []
