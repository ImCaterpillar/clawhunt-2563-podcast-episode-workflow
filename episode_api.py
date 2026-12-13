"""Workbench episode transition endpoint."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints

from episode_flow import Actor, EpisodeError, EpisodeFlow


class TransitionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
    comment: Annotated[str, StringConstraints(pattern=r"^[^\x00]*$", max_length=1000)]
    scheduled_at: AwareDatetime | None = None


class TransitionResponse(BaseModel):
    transition_id: UUID
    episode_id: UUID
    from_status: str
    status: str
    scheduled_at: AwareDatetime | None
    published_at: AwareDatetime | None


def build_router(flow: EpisodeFlow, current_actor):
    router = APIRouter(prefix="/api/admin/podcast/episodes", tags=["Podcast lifecycle"])

    @router.post("/{id}/transitions", response_model=TransitionResponse)
    def transition(id: UUID, request: TransitionRequest, actor: Actor = Depends(current_actor)):
        try:
            return flow.transition(actor, id, **request.model_dump())
        except EpisodeError as error:
            raise HTTPException(error.code, detail=jsonable_encoder(error.data)) from error

    return router
