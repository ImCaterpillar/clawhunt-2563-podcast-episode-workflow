"""Work through the public FastAPI and host transaction boundaries."""
from dataclasses import replace
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from episode_flow import EpisodeError
from proof_database import isolated_url
from test_episode_flow import NOW, FUTURE, rig


def test_proof_refuses_an_existing_host_url(monkeypatch):
    monkeypatch.delenv("PODCAST_PROOF_SOCKET", raising=False)
    monkeypatch.setenv("PODCAST_FLOW_DATABASE_URL", "postgresql://invalid.invalid/host")
    with pytest.raises(RuntimeError, match="run_proof"):
        isolated_url()


def test_openapi_identity_and_schedule_contract(rig):
    spec = rig.app().openapi()
    assert list(spec["paths"]) == ["/api/admin/podcast/episodes/{id}/transitions"]
    schema = spec["components"]["schemas"]["TransitionRequest"]
    assert set(schema["required"]) == {"action", "comment"} and schema["additionalProperties"] is False
    episode = rig.add("ready")
    for body in ({"action": "publish"}, {"action": "publish", "comment": "a\0b"},
                 {"action": "publish", "comment": "", "actor_id": str(uuid4())},
                 {"action": "publish", "comment": "", "scheduled_at": FUTURE.isoformat()},
                 {"action": "schedule", "comment": "", "scheduled_at": (NOW - timedelta(seconds=1)).isoformat()}):
        assert rig.post_body(episode, body).status_code == 422
    assert rig.logs(episode) == [] and rig.gate_calls == []
    reply = rig.post(episode, "schedule", comment="", scheduled_at="2026-12-06T19:00:00+08:00")
    assert reply.status_code == 200 and rig.read(episode)["scheduled_at"] == FUTURE
    assert UUID(reply.json()["transition_id"]) == rig.logs(episode)[0]["id"]


def test_draft_constraint_and_first_editing_survive_both_return_paths(rig):
    episode = rig.add("draft")
    with pytest.raises(sa.exc.IntegrityError), rig.engine.begin() as db:
        db.execute(rig.episode.update().where(rig.episode.c.id == episode).values(status="staff_review"))
    with rig.engine.begin() as db:
        assert rig.flow.update_draft_stage(db, rig.actor, episode, "editing")
    assert rig.post(episode, "submit").status_code == 200
    assert rig.read(episode)["production_stage"] is None
    assert rig.post(episode, "reject").status_code == 200
    rig.clock += timedelta(days=1)
    with rig.engine.begin() as db:
        for stage in ("editing", None, "recording"):
            assert rig.flow.update_draft_stage(db, rig.actor, episode, stage)
    assert rig.post(episode, "submit").status_code == 200
    assert rig.post(episode, "approve").status_code == 200
    with rig.engine.begin() as db:
        rig.flow.record_guest_outcome(db, rig.site, episode, rig.system, "guest_requested_changes", "请补录")
    assert rig.read(episode)["status"] == "draft"
    assert rig.read(episode)["production_stage"] is None
    items = [row for row in rig.logs(episode) if row["action"] == "stage_change"]
    assert len(items) == 4
    assert [x["created_at"] for x in items if x["to_stage"] == "editing"] == [NOW, rig.clock]
    assert sum(x["from_stage"] == "editing" and x["to_stage"] is None for x in items) == 1


def test_approval_hook_uses_log_id_and_rolls_back_on_failure(rig):
    episode = rig.add("staff_review")
    observed = []

    def capture(db, actor, episode_id, round_id):
        assert actor == rig.actor and episode_id == episode
        assert db.scalar(sa.select(rig.episode.c.status).where(rig.episode.c.id == episode)) == "guest_confirming"
        assert db.scalar(sa.select(rig.history.c.id).where(rig.history.c.episode_id == episode)) == round_id
        assert rig.read(episode)["status"] == "staff_review"
        observed.append(round_id)
        if len(observed) == 1:
            raise RuntimeError("confirmation not issued")

    rig.flow.on_guest_confirming = capture
    with pytest.raises(RuntimeError, match="not issued"):
        rig.flow.transition(rig.actor, episode, "approve", "")
    assert rig.logs(episode) == [] and rig.read(episode)["status"] == "staff_review"
    result = rig.post(episode, "approve")
    event, = rig.logs(episode)
    assert UUID(result.json()["transition_id"]) == event["id"] == observed[1]
    assert observed[0] != observed[1]
    assert rig.post(episode, "approve").status_code == 409 and len(observed) == 2


def test_gate_uuid_roundtrip_and_malformed_decisions_cannot_publish(rig):
    episode = rig.add("ready")
    guest = uuid4()
    rig.reasons = [{"code": "CONSENT_MISSING", "message": "待补签", "guest_id": guest}]
    response = rig.post(episode, "publish")
    assert response.status_code == 422 and response.json()["detail"]["reasons"][0]["guest_id"] == str(guest)
    for bad in (None, {}, {"passed": "false", "reasons": []}, {"passed": 1, "reasons": []},
                {"passed": True}, {"passed": False, "reasons": None}, {"passed": True, "reasons": ["blocked"]}):
        rig.flow.check_publish_gate = lambda db, eid: bad
        reply = rig.post(episode, "publish")
        assert reply.status_code == 422 and reply.json()["detail"]["reasons"][0]["code"] == "GATE_INVALID"
    assert rig.read(episode)["status"] == "ready" and rig.logs(episode) == []
    failed, valid = sorted([rig.add("scheduled"), rig.add("scheduled")])
    rig.flow.check_publish_gate = lambda db, eid: {"passed": True, "reasons": []} if eid == valid else {}
    result = rig.flow.publish_due(rig.site, rig.system)
    assert result["published"] == [valid] and result["blocked"][0]["episode_id"] == failed
    assert rig.read(failed)["status"] == "scheduled" and rig.logs(failed) == []


def test_editor_scope_and_stage_writes_require_a_real_change(rig):
    episode = rig.add("draft", production_stage=None)
    for role, stage, status in (("podcast_viewer", "editing", 403), ("podcast_editor", "bad", 422)):
        with pytest.raises(EpisodeError) as exc, rig.engine.begin() as db:
            rig.flow.update_draft_stage(db, replace(rig.actor, role=role), episode, stage)
        assert exc.value.code == status
    assert rig.logs(episode) == []
    with rig.engine.begin() as db:
        for stage in ("topic", "inviting", "recording", "editing"):
            assert rig.flow.update_draft_stage(db, rig.actor, episode, stage)
            assert not rig.flow.update_draft_stage(db, rig.actor, episode, stage)
            rig.clock += timedelta(minutes=1)
    assert [(row["from_stage"], row["to_stage"]) for row in rig.logs(episode)] == [
        (None, "topic"), ("topic", "inviting"), ("inviting", "recording"), ("recording", "editing")]
