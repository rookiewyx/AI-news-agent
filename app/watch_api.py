"""Workspace-only endpoints. A subscription never grants permission to download papers."""
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

router = APIRouter(prefix="/api/watches", tags=["持续研究"])


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Follow(Contract):
    report_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class Paper(Contract):
    id: str = Field(pattern=r"^[0-9a-f]{24}$")
    revision: int = Field(ge=0)


class Download(Contract):
    request_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    papers: list[Paper] = Field(min_length=1, max_length=5)

    @field_validator("papers")
    @classmethod
    def distinct(cls, papers):
        if len(set(p.id for p in papers)) != len(papers):
            raise ValueError("请勿重复选择论文")
        return papers


@router.get("")
async def watches(request: Request):
    return {"items": await request.app.state.workspace.watches.list()}


@router.post("")
async def follow(request: Request, body: Follow):
    return await request.app.state.workspace.watches.create(body.report_id)


@router.delete("/{key}")
async def unfollow(request: Request, key: str):
    return await request.app.state.workspace.watches.manage(key, "delete")


@router.post("/{key}/fulltext", status_code=202)
async def fulltext(request: Request, key: str, body: Download):
    workspace = request.app.state.workspace
    return await workspace.watches.fulltext(workspace.batches, key, body.request_id, body.papers)


@router.post("/{key}/{action}")
async def manage(request: Request, key: str, action: Literal["pause", "resume", "check"]):
    return await request.app.state.workspace.watches.manage(key, action)
