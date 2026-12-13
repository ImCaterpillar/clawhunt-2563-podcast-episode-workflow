"""Programme lifecycle, release gate and durable transition history."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

import sqlalchemy as sa


PUBLIC = {
    ("draft", "submit"): "staff_review",
    ("staff_review", "approve"): "guest_confirming",
    ("staff_review", "reject"): "draft",
    ("ready", "schedule"): "scheduled",
    ("ready", "publish"): "published",
    ("scheduled", "cancel_schedule"): "ready",
    ("published", "unpublish"): "unpublished",
    ("unpublished", "republish"): "published",
    ("unpublished", "archive"): "archived",
}
GUEST = {
    ("guest_confirming", "guest_confirmed"): "ready",
    ("guest_confirming", "guest_requested_changes"): "draft",
}
SCHEDULED = {("scheduled", "scheduled_publish"): "published"}
INTERNAL = {action for _, action in GUEST | SCHEDULED}
STAGES = {"topic", "inviting", "recording", "editing"}


@dataclass(frozen=True)
class Site:
    org_id: UUID
    site_id: UUID


@dataclass(frozen=True)
class Actor:
    site: Site
    id: UUID
    role: str


class EpisodeError(Exception):
    def __init__(self, code: int, message: str, **data):
        self.code = code
        self.data = {"message": message, **data}
        super().__init__(message)


def target_status(transitions, current, action):
    target = transitions.get((current, action))
    if target is None:
        raise EpisodeError(409, "当前节目状态不允许此动作", current_status=current)
    return target


class EpisodeFlow:
    def __init__(self, engine: sa.Engine, episodes: sa.Table, transitions: sa.Table,
                 check_publish_gate: Callable[[sa.Connection, UUID], Mapping],
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC), *,
                 on_guest_confirming: Callable[[sa.Connection, Actor, UUID, UUID], None] | None = None):
        self.engine = engine
        self.episodes = episodes
        self.transitions = transitions
        self.check_publish_gate = check_publish_gate
        self.clock = clock
        self.on_guest_confirming = on_guest_confirming

    def _in_scope(self, site):
        c = self.episodes.c
        return (c.org_id == site.org_id, c.site_id == site.site_id, c.deleted_at.is_(None))

    def _episode(self, db, site, episode_id):
        row = db.execute(sa.select(self.episodes).where(
            self.episodes.c.id == episode_id, *self._in_scope(site),
        ).with_for_update()).mappings().one_or_none()
        if row is None:
            raise EpisodeError(404, "没有找到节目")
        return row

    def _append_log(self, db, episode, actor_id, at, to_status, action, comment, **stage):
        event_id = uuid4()
        db.execute(self.transitions.insert().values(
            id=event_id, org_id=episode["org_id"], site_id=episode["site_id"], episode_id=episode["id"],
            from_status=episode["status"], to_status=to_status, action=action, actor_id=actor_id,
            comment=comment, created_at=at, created_by=actor_id, updated_at=at, **stage,
        ))
        return event_id

    def _apply(self, db, episode, actor_id, at, transitions, action, comment, scheduled_at=None):
        target = target_status(transitions, episode["status"], action)
        changes = {"status": target, "updated_at": at, "scheduled_at": None}
        if episode["status"] == "draft":
            # The host schema only allows a production stage while the episode is a draft.
            changes["production_stage"] = None
        if action == "schedule":
            if (scheduled_at is None or scheduled_at.utcoffset() is None or scheduled_at <= at):
                raise EpisodeError(422, "定时发布需要未来的带时区时间")
            changes["scheduled_at"] = scheduled_at
        elif scheduled_at is not None:
            raise EpisodeError(422, "只有 schedule 接受 scheduled_at")

        if target == "published":
            decision = self.check_publish_gate(db, episode["id"])
            if (not isinstance(decision, Mapping) or type(decision.get("passed")) is not bool
                    or not isinstance(decision.get("reasons"), list)
                    or (decision["passed"] and decision["reasons"])):
                raise EpisodeError(422, "发布闸门结果无效", reasons=[
                    {"code": "GATE_INVALID", "guest_id": None, "message": "请复核闸门返回格式"}
                ])
            if not decision["passed"]:
                raise EpisodeError(422, "发布闸门未通过", reasons=decision["reasons"])
            changes["published_at"] = at

        db.execute(self.episodes.update().where(self.episodes.c.id == episode["id"]).values(**changes))
        event_id = self._append_log(db, episode, actor_id, at, target, action, comment)
        return {"transition_id": event_id, "episode_id": episode["id"], "from_status": episode["status"], "status": target,
                "scheduled_at": changes["scheduled_at"],
                "published_at": changes.get("published_at", episode["published_at"])}

    def transition(self, actor, episode_id, action, comment, scheduled_at=None):
        """Entry point for workbench staff. Internal actions have separate call sites."""
        with self.engine.begin() as db:
            episode = self._episode(db, actor.site, episode_id)
            if action in INTERNAL:
                raise EpisodeError(403, "该动作仅由内部确认或定时任务发起")
            permitted = actor.role == "podcast_admin" or (actor.role == "podcast_editor" and action == "submit")
            if not permitted:
                raise EpisodeError(403, "当前角色不可执行此动作")
            result = self._apply(db, episode, actor.id, self.clock(), PUBLIC, action, comment, scheduled_at)
            if result["status"] == "guest_confirming" and self.on_guest_confirming is not None:
                self.on_guest_confirming(db, actor, episode_id, result["transition_id"])
            return result

    def record_guest_outcome(self, db, site, episode_id, actor_id,
                             outcome: Literal["guest_confirmed", "guest_requested_changes"], comment):
        """Call inside the trusted confirmation transaction after all guests confirm or one requests changes."""
        episode = self._episode(db, site, episode_id)
        return self._apply(db, episode, actor_id, self.clock(), GUEST, outcome, comment)

    def update_draft_stage(self, db, actor, episode_id, stage, comment=""):
        """Host editing entry point. Called inside the same transaction as draft edits."""
        episode = self._episode(db, actor.site, episode_id)
        if actor.role not in ("podcast_admin", "podcast_editor"):
            raise EpisodeError(403, "当前角色不可更新制作阶段")
        if episode["status"] != "draft":
            raise EpisodeError(409, "只有草稿可更新制作阶段", current_status=episode["status"])
        if stage is not None and stage not in STAGES:
            raise EpisodeError(422, "制作阶段必须是 topic、inviting、recording 或 editing，也可清空")
        if episode["production_stage"] == stage:
            return False
        at = self.clock()
        db.execute(self.episodes.update().where(self.episodes.c.id == episode_id).values(
            production_stage=stage, updated_at=at,
        ))
        self._append_log(db, episode, actor.id, at, "draft", "stage_change", comment,
                         from_stage=episode["production_stage"], to_stage=stage)
        return True

    def publish_due(self, site, actor_id):
        """Run a tick. Hold per-episode locks only while rechecking and committing that episode."""
        due_at = self.clock()
        c = self.episodes.c
        condition = (*self._in_scope(site), c.status == "scheduled", c.scheduled_at <= due_at)
        published, blocked = [], []
        cursor = None
        while True:
            query = sa.select(c.id).where(*condition).order_by(c.id).limit(100)
            if cursor is not None:
                query = query.where(c.id > cursor)
            with self.engine.connect() as db:
                candidates = db.scalars(query).all()
            if not candidates:
                break
            cursor = candidates[-1]
            for episode_id in candidates:
                try:
                    with self.engine.begin() as db:
                        episode = db.execute(sa.select(self.episodes).where(
                            c.id == episode_id, *condition,
                        ).with_for_update(skip_locked=True)).mappings().one_or_none()
                        if episode is None:
                            continue
                        self._apply(db, episode, actor_id, self.clock(), SCHEDULED,
                                    "scheduled_publish", "定时发布")
                    published.append(episode_id)
                except EpisodeError as error:
                    if error.code != 422:
                        raise
                    blocked.append({"episode_id": episode_id, "status_code": error.code, **error.data})
        return {"published": published, "blocked": blocked}


def install_publish_job(scheduler, flow, scopes, system_actor_id):
    def tick():
        return [flow.publish_due(site, system_actor_id) for site in scopes()]

    return scheduler.add_job(tick, trigger="interval", minutes=1, id="podcast-scheduled-publish",
                             replace_existing=True, max_instances=1, coalesce=True)
