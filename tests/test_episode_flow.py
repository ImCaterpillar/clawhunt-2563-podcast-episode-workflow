import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from os import environ
from pathlib import Path
import re
from threading import Event
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from episode_api import build_router
from episode_flow import Actor, EpisodeError, EpisodeFlow, GUEST, PUBLIC, SCHEDULED, Site, install_publish_job, target_status


NOW = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
FUTURE = NOW + timedelta(hours=1)
EDGES = [
    ("draft", "submit", "staff_review", "staff"),
    ("staff_review", "approve", "guest_confirming", "staff"),
    ("staff_review", "reject", "draft", "staff"),
    ("guest_confirming", "guest_confirmed", "ready", "guest_job"),
    ("guest_confirming", "guest_requested_changes", "draft", "guest_job"),
    ("ready", "schedule", "scheduled", "staff"),
    ("ready", "publish", "published", "staff"),
    ("scheduled", "scheduled_publish", "published", "timer"),
    ("scheduled", "cancel_schedule", "ready", "staff"),
    ("published", "unpublish", "unpublished", "staff"),
    ("unpublished", "republish", "published", "staff"),
    ("unpublished", "archive", "archived", "staff"),
]
REASONS = [
    {"code": "CONSENT_MISSING", "guest_id": None, "message": "缺授权"},
    {"code": "RISK_OPEN", "guest_id": None, "message": "内容风险待审"},
]


@dataclass
class Rig:
    engine: sa.Engine
    episode: sa.Table
    history: sa.Table
    site: Site = field(default_factory=lambda: Site(uuid4(), uuid4()))
    clock: datetime = NOW
    reasons: list = field(default_factory=list)
    gate_calls: list = field(default_factory=list)

    def __post_init__(self):
        self.actor = Actor(self.site, uuid4(), "podcast_admin")
        self.system = uuid4()
        self.flow = EpisodeFlow(self.engine, self.episode, self.history, self.check_publish_gate, lambda: self.clock)

    def check_publish_gate(self, db, episode_id):
        """Configurable local stub of the bound release gate, using only synthetic decisions."""
        self.gate_calls.append(episode_id)
        return {"passed": not self.reasons, "reasons": self.reasons}

    def add(self, status, site=None, **values):
        site = site or self.site
        if status == "scheduled":
            values.setdefault("scheduled_at", NOW)
        if status in ("published", "unpublished"):
            values.setdefault("published_at", NOW - timedelta(days=1))
        if status == "draft":
            values.setdefault("production_stage", "recording")
        episode_id = uuid4()
        with self.engine.begin() as db:
            db.execute(self.episode.insert().values(id=episode_id, org_id=site.org_id, site_id=site.site_id,
                       created_by=self.actor.id, status=status, **values))
        return episode_id

    def post(self, episode_id, action, actor=None, comment="测试流转意见", **extra):
        return self.post_body(episode_id, {"action": action, "comment": comment, **extra}, actor)

    def app(self, actor=None):
        app = FastAPI()
        app.include_router(build_router(self.flow, lambda: actor or self.actor))
        return app

    def post_body(self, episode_id, body, actor=None):
        async def send():
            transport = ASGITransport(app=self.app(actor))
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.post(f"/api/admin/podcast/episodes/{episode_id}/transitions", json=body)
        return asyncio.run(send())

    def read(self, episode_id):
        with self.engine.connect() as db:
            return db.execute(sa.select(self.episode).where(self.episode.c.id == episode_id)).mappings().one()

    def logs(self, episode_id):
        with self.engine.connect() as db:
            return db.execute(sa.select(self.history).where(self.history.c.episode_id == episode_id)
                              .order_by(self.history.c.created_at)).mappings().all()


@pytest.fixture
def rig():
    from proof_database import isolated_url
    engine = sa.create_engine(isolated_url(), hide_parameters=True)
    try:
        with engine.connect() as db:
            directory = Path(db.exec_driver_sql("SHOW data_directory").scalar_one())
            if directory.resolve() != (Path(environ["PODCAST_PROOF_SOCKET"]) / "pg").resolve():
                pytest.fail("The PostgreSQL instance does not belong to this run")
        meta = sa.MetaData()
        meta.reflect(bind=engine, only=["podcast_episodes", "episode_transitions"])
        yield Rig(engine, meta.tables["podcast_episodes"], meta.tables["episode_transitions"])
    finally:
        engine.dispose()


def test_a1_diagram_contract_and_illegal_state_matrix():
    diagram = Path("docs/episode-state.mmd").read_text(encoding="utf-8")
    diagram_edges = re.findall(r"^\s*(\w+)\s+-->\s+(\w+):\s+(\w+)\s*$", diagram, re.MULTILINE)
    assert set(diagram_edges) == {(start, stop, action) for start, action, stop, _ in EDGES}
    assert len(diagram_edges) == len(EDGES) == 12
    edges_by_status = {(start, action): stop for start, action, stop, _ in EDGES}
    flows = PUBLIC | GUEST | SCHEDULED
    assert flows == edges_by_status
    for current in {status for start, _, stop, _ in EDGES for status in (start, stop)}:
        for action in {act for _, act, _, _ in EDGES}:
            if (current, action) in edges_by_status:
                assert target_status(flows, current, action) == edges_by_status[(current, action)]
            else:
                with pytest.raises(EpisodeError) as raised:
                    target_status(flows, current, action)
                assert raised.value.code == 409 and raised.value.data["current_status"] == current
    print("A1 Mermaid and implementation match 12 legal transitions, all other 84 pairs yield 409")


@pytest.mark.parametrize(("start", "action", "stop", "mode"), EDGES, ids=[row[1] for row in EDGES])
def test_a1_every_legal_edge_persists_exact_activity(rig, start, action, stop, mode):
    episode_id = rig.add(start)
    actor_id = rig.actor.id
    comment = "测试流转意见"
    if mode == "guest_job":
        actor_id = rig.system
        with rig.engine.begin() as db:
            result = rig.flow.record_guest_outcome(db, rig.site, episode_id, actor_id, action, comment)
        assert result["status"] == stop
    elif mode == "timer":
        actor_id, comment = rig.system, "定时发布"
        assert rig.flow.publish_due(rig.site, actor_id) == {"published": [episode_id], "blocked": []}
    else:
        fields = {"scheduled_at": FUTURE.isoformat()} if action == "schedule" else {}
        reply = rig.post(episode_id, action, comment=comment, **fields)
        assert reply.status_code == 200, reply.text
        assert reply.json()["status"] == stop

    row = rig.read(episode_id)
    assert row["status"] == stop
    assert row["scheduled_at"] == (FUTURE if stop == "scheduled" else None)
    if stop == "published":
        assert row["published_at"] == NOW and rig.gate_calls == [episode_id]
    else:
        assert rig.gate_calls == []
    event, = rig.logs(episode_id)
    assert (event["from_status"], event["to_status"], event["action"]) == (start, stop, action)
    assert (event["actor_id"], event["comment"], event["created_at"]) == (actor_id, comment, NOW)
    assert (event["org_id"], event["site_id"]) == (rig.site.org_id, rig.site.site_id)


def test_a2_invalid_transition_has_rest_status_and_no_log(rig):
    episode_id = rig.add("draft")
    reply = rig.post(episode_id, "publish")
    assert reply.status_code == 409
    assert reply.json()["detail"]["current_status"] == "draft"
    assert rig.read(episode_id)["status"] == "draft"
    assert rig.logs(episode_id) == [] and rig.gate_calls == []
    print("A2 draft → publish returns HTTP 409, detail.current_status=draft, no gate or log")


def test_a3_two_worker_instances_overlap_at_the_database_row_lock(rig):
    episode_id = rig.add("scheduled")
    first_acquired = Event()
    finish_first = Event()

    def slow_gate(db, checked_id):
        first_acquired.set()
        assert finish_first.wait(timeout=8)
        return rig.check_publish_gate(db, checked_id)

    first = EpisodeFlow(rig.engine, rig.episode, rig.history, slow_gate, lambda: NOW)
    second = EpisodeFlow(rig.engine, rig.episode, rig.history, rig.check_publish_gate, lambda: NOW)
    with ThreadPoolExecutor(max_workers=2) as workers:
        locked = workers.submit(first.publish_due, rig.site, rig.system)
        try:
            assert first_acquired.wait(timeout=5)
            competing = workers.submit(second.publish_due, rig.site, uuid4())
            assert competing.result(timeout=5) == {"published": [], "blocked": []}
        finally:
            finish_first.set()
        assert locked.result(timeout=8) == {"published": [episode_id], "blocked": []}

    assert second.publish_due(rig.site, rig.system)["published"] == []
    assert rig.read(episode_id)["status"] == "published"
    assert rig.gate_calls == [episode_id]
    event, = rig.logs(episode_id)
    assert event["action"] == "scheduled_publish" and event["actor_id"] == rig.system
    print("A3 two workers explicitly overlap while holding the PostgreSQL row lock: one publication, one gate, one log")


@pytest.mark.parametrize(("status", "action"), [("ready", "publish"), ("unpublished", "republish")])
def test_a4_gate_rejection_returns_422_and_structured_reasons(rig, status, action):
    episode_id = rig.add(status)
    rig.reasons = REASONS
    response = rig.post(episode_id, action)
    assert response.status_code == 422
    assert response.json()["detail"]["reasons"] == REASONS
    assert rig.read(episode_id)["status"] == status and rig.logs(episode_id) == []
    assert rig.gate_calls == [episode_id]
    print(f"A4 {action}: HTTP 422 with CONSENT_MISSING and RISK_OPEN; no transition written")


def test_gate_denies_scheduler_without_state_change_then_rechecks(rig):
    episode_id = rig.add("scheduled")
    rig.reasons = REASONS
    result = rig.flow.publish_due(rig.site, rig.system)
    assert result["published"] == []
    blocked, = result["blocked"]
    assert blocked["status_code"] == 422 and blocked["reasons"] == REASONS
    assert rig.read(episode_id)["status"] == "scheduled" and rig.logs(episode_id) == []
    rig.reasons = []
    assert rig.flow.publish_due(rig.site, rig.system)["published"] == [episode_id]
    assert len(rig.logs(episode_id)) == 1


def test_workbench_denies_internal_actions_and_respects_identity_scope(rig):
    episode_id = rig.add("guest_confirming")
    for action in ("guest_confirmed", "guest_requested_changes", "scheduled_publish"):
        assert rig.post(episode_id, action).status_code == 403
    assert rig.logs(episode_id) == []
    draft = rig.add("draft")
    viewer = replace(rig.actor, role="podcast_viewer")
    editor = replace(rig.actor, role="podcast_editor")
    same_org_other_site = replace(rig.actor, site=Site(rig.site.org_id, uuid4()))
    assert rig.post(draft, "submit", viewer).status_code == 403
    assert rig.post(draft, "submit", same_org_other_site).status_code == 404
    assert rig.post(draft, "submit", replace(rig.actor, site=Site(uuid4(), rig.site.site_id))).status_code == 404
    assert rig.post(draft, "submit", editor).status_code == 200
    assert rig.post(draft, "approve", editor).status_code == 403
    assert rig.post(rig.add("draft", deleted_at=NOW), "submit").status_code == 404


def test_stage_events_link_to_cycle_metrics_and_skip_identical_writes(rig):
    episode_id = rig.add("draft")
    with rig.engine.begin() as db:
        assert rig.flow.update_draft_stage(db, rig.actor, episode_id, "editing", "素材制作可统计")
        assert not rig.flow.update_draft_stage(db, rig.actor, episode_id, "editing", "无需重复记入")
    row, = rig.logs(episode_id)
    assert (row["action"], row["from_status"], row["to_status"]) == ("stage_change", "draft", "draft")
    assert (row["from_stage"], row["to_stage"], row["created_at"]) == ("recording", "editing", NOW)
    assert row["actor_id"] == rig.actor.id and row["comment"] == "素材制作可统计"
    assert rig.read(episode_id)["production_stage"] == "editing"
    assert rig.post(episode_id, "submit").status_code == 200
    with pytest.raises(EpisodeError) as interrupted, rig.engine.begin() as db:
        rig.flow.update_draft_stage(db, rig.actor, episode_id, "topic")
    assert interrupted.value.code == 409
    assert len(rig.logs(episode_id)) == 2


def test_crash_during_history_update_rolls_back_episode(rig, monkeypatch):
    episode_id = rig.add("ready")

    def failed_write(*args, **kwargs):
        raise RuntimeError("synthetic log write failure")

    with monkeypatch.context() as patch:
        patch.setattr(rig.flow, "_append_log", failed_write)
        with pytest.raises(RuntimeError, match="log write failure"):
            rig.flow.transition(rig.actor, episode_id, "publish", "测试回滚")
    assert rig.read(episode_id)["status"] == "ready" and rig.logs(episode_id) == []
    assert rig.post(episode_id, "publish").status_code == 200
    assert len(rig.logs(episode_id)) == 1


def test_scheduled_at_validation_and_one_minute_registration(rig):
    episode_id = rig.add("ready")
    for fields in ({}, {"scheduled_at": NOW.isoformat()}, {"scheduled_at": "2026-12-06T11:00:00"}):
        assert rig.post(episode_id, "schedule", **fields).status_code == 422
    assert rig.post(episode_id, "schedule", scheduled_at=FUTURE.isoformat()).status_code == 200
    assert rig.gate_calls == []

    class Scheduler:
        def add_job(self, work, **config):
            self.work, self.config = work, config
            return config["id"]

    scheduler = Scheduler()
    other = rig.add("scheduled", site=Site(uuid4(), uuid4()))
    deleted = rig.add("scheduled", deleted_at=NOW)
    assert install_publish_job(scheduler, rig.flow, lambda: [rig.site], rig.system) == "podcast-scheduled-publish"
    assert scheduler.config == {"trigger": "interval", "minutes": 1, "id": "podcast-scheduled-publish",
                                "replace_existing": True, "max_instances": 1, "coalesce": True}
    assert scheduler.work() == [{"published": [], "blocked": []}]
    rig.clock = FUTURE
    assert scheduler.work() == [{"published": [episode_id], "blocked": []}]
    assert rig.gate_calls == [episode_id]
    assert rig.logs(other) == rig.logs(deleted) == []
