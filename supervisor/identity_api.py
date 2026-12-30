"""跨渠道认人的接口：管理员在控制台手动关联和解除，适配器替私聊里的用户发码、验码。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from engine import identity_links, memory_subjects
from engine.identity_links import BY_ADMIN, BY_CODE, LinkError, Member, Person
from platforms.descriptor import CHANNEL_PRIVATE, STATE_ALIASES
from platforms.registry import all_platforms, conversation_channel, platform_state_path

from .admin_api import verify_admin_token
from .identity_codes import CODE_TTL_SEC, BindingCodes, CodeError

_USER_BUCKET = "users"


class LinkRequest(BaseModel):
    aliases: list[str]


class CodeRequest(BaseModel):
    alias: str
    # 这条指令是在哪个会话里发的。只认私聊：码在群里要或者交，全群的人都看得见。
    conversation_key: str
    code: str = ""


def alias_platforms(workspace_root: Path) -> dict[str, str]:
    """每个人的别名是哪个平台发的，从各平台的别名表里读。两个平台都记着的别名认不出归属，不给。"""
    found: dict[str, set[str]] = {}
    for platform in all_platforms():
        try:
            document = json.loads(platform_state_path(platform, STATE_ALIASES, workspace_root).read_text("utf-8"))
        except (OSError, ValueError):
            continue
        bucket = document.get(_USER_BUCKET) if isinstance(document, dict) else None
        for entry in (bucket.values() if isinstance(bucket, dict) else ()):
            alias = str(entry.get("alias") or "").strip() if isinstance(entry, dict) else ""
            if alias:
                found.setdefault(alias, set()).add(platform.id)
    return {alias: next(iter(platforms)) for alias, platforms in found.items() if len(platforms) == 1}


def _member(platforms: dict[str, str], alias: Any) -> Member:
    text = str(alias or "").strip()
    platform = platforms.get(text)
    if not platform:
        raise HTTPException(status_code=404, detail=f"没有 {text} 这个人，或者认不出这是哪个平台上的身份")
    return Member(text, platform)


def _private_member(workspace_root: Path, request: CodeRequest) -> Member:
    """发指令的这个人。会话得是某个平台的私聊，别名得是那个平台发的：适配器传错了也不能把码发到群里。"""
    found = conversation_channel(request.conversation_key)
    if found is None or found[1].kind != CHANNEL_PRIVATE:
        raise HTTPException(status_code=403, detail="认人只能在私聊里做")
    member = _member(alias_platforms(workspace_root), request.alias)
    if member.platform != found[0].id:
        raise HTTPException(status_code=403, detail="这个身份不是这个渠道上的")
    return member


def _person_payload(person: Person, names: dict[str, str]) -> dict[str, Any]:
    return {
        **person.payload(),
        "members": [
            {"alias": member.alias, "platform": member.platform, "display_name": names.get(member.alias, "")}
            for member in person.members
        ],
    }


def _overview(workspace_root: Path) -> dict[str, Any]:
    roster = memory_subjects.load_roster(workspace_root)
    names = {alias: str(entry.get("display_name") or "").strip() for alias, entry in roster.items()}
    platforms = alias_platforms(workspace_root)
    persons = identity_links.load_persons(workspace_root)
    linked = {alias for person in persons for alias in person.aliases}
    return {
        "persons": [_person_payload(person, names) for person in persons],
        # 能拿来关联的人：建过档、认得出平台的。没主动找过 bot 的人没有记忆可共享。
        "candidates": [
            {
                "alias": alias, "platform": platforms[alias], "display_name": names[alias],
                "last_seen": str(roster[alias].get("last_seen") or ""), "linked": alias in linked,
            }
            for alias in sorted(roster) if alias in platforms
        ],
    }


def create_identity_router(state: Any, codes: BindingCodes) -> APIRouter:
    router = APIRouter(dependencies=[Depends(verify_admin_token)])
    root = Path(state.workspace_root)

    def audit(type_: str, person: Person | None = None, **payload: Any) -> None:
        aliases = {"aliases": list(person.aliases)} if person is not None else {}
        state.eventlog.append(session_id="", component="supervisor", type_=type_, payload={**aliases, **payload})

    def link(first: Member, second: Member, by: str) -> Person:
        try:
            person = identity_links.link(root, first, second, by=by)
        except LinkError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        # 认成一个人以后两边的记忆互通，出了事必须查得到是谁在什么时候认的。
        audit("identity_linked", person, by=by)
        return person

    @router.get("/links")
    def list_links() -> dict[str, Any]:
        return _overview(root)

    @router.post("/links")
    def create_link(payload: LinkRequest) -> dict[str, Any]:
        if len(payload.aliases) != 2:
            raise HTTPException(status_code=400, detail="一次关联两个身份")
        platforms = alias_platforms(root)
        link(_member(platforms, payload.aliases[0]), _member(platforms, payload.aliases[1]), BY_ADMIN)
        return _overview(root)

    @router.delete("/links/{alias}")
    def delete_link(alias: str) -> dict[str, Any]:
        if not identity_links.unlink(root, alias):
            raise HTTPException(status_code=404, detail=f"{alias} 没有和别的身份关联着")
        audit("identity_unlinked", alias=alias)
        return _overview(root)

    @router.post("/codes")
    def issue_code(payload: CodeRequest) -> dict[str, Any]:
        return {"code": codes.issue(_private_member(root, payload)), "expires_in": int(CODE_TTL_SEC)}

    @router.post("/codes/redeem")
    def redeem_code(payload: CodeRequest) -> dict[str, Any]:
        redeemer = _private_member(root, payload)
        try:
            issuer = codes.redeem(payload.code, redeemer)
        except CodeError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        person = link(issuer, redeemer, BY_CODE)
        return {"ok": True, "members": person.payload()["members"]}

    return router
