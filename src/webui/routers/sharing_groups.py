"""独立相通组管理；同步端点由 WebUI 线程池执行。"""

from itertools import combinations

from fastapi import APIRouter, HTTPException, Query

from src.services import sharing_group_service as service

router = APIRouter(prefix="/sharing-groups", tags=["Sharing groups"])


@router.get("")
def list_groups():
    groups = service.list_groups()
    enabled = []
    for group in groups:
        members = service.resolved_members(group)
        group["resolved_ids"] = sorted(members)
        if group["enabled"] and group["capabilities"].get("jargon"):
            enabled.append((group, members))
    overlaps = [
        dict(left=a["name"], right=b["name"], member=member)
        for (a, a_members), (b, b_members) in combinations(enabled, 2)
        if (member := service.jargon_group_overlap(a, b, a_members, b_members))
    ]
    return {"data": groups, "capabilities": service.CAPABILITIES, "jargon_conflicts": overlaps}


@router.post("")
def create_group(data: service.GroupInput):
    try:
        return service.save_group(data)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.put("/{group_id}")
def update_group(group_id: str, data: service.GroupInput):
    if data.revision is None:
        raise HTTPException(422, "更新相通组必须提供 revision")
    try:
        return service.save_group(data, group_id)
    except KeyError as exc:
        raise HTTPException(404, "相通组不存在") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.delete("/{group_id}")
def delete_group(group_id: str, revision: int = Query(ge=1)):
    try:
        service.delete_group(group_id, revision)
        return {"success": True}
    except KeyError as exc:
        raise HTTPException(404, "相通组不存在") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
