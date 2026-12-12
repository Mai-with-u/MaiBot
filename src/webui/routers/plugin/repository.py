from fastapi import APIRouter, HTTPException
from pathlib import Path

import asyncio

from src.common.logger import get_logger
from src.config.config import MMC_VERSION
from src.webui.services.git_mirror_service import get_git_mirror_service

from .schemas import (
    CloneRepositoryRequest,
    CloneRepositoryResponse,
    GitStatusResponse,
    VersionResponse,
)
from .support import get_plugins_dir, parse_version, validate_safe_path

logger = get_logger("webui.plugin_routes")

router = APIRouter()


@router.get("/version", response_model=VersionResponse)
def get_maimai_version() -> VersionResponse:
    major, minor, patch = parse_version(MMC_VERSION)
    return VersionResponse(version=MMC_VERSION, version_major=major, version_minor=minor, version_patch=patch)


@router.get("/git-status", response_model=GitStatusResponse)
def check_git_status() -> GitStatusResponse:
    service = get_git_mirror_service()
    return GitStatusResponse(**service.check_git_installed())


def _clone_target(user_path: str) -> Path:
    base = get_plugins_dir()
    target = validate_safe_path(user_path, base)
    if (base / user_path).is_symlink():
        raise HTTPException(status_code=409, detail="克隆目标不能是符号链接")
    return target


@router.post("/clone", response_model=CloneRepositoryResponse)
async def clone_repository(
    request: CloneRepositoryRequest,
) -> CloneRepositoryResponse:
    logger.info(f"收到克隆仓库请求: {request.owner}/{request.repo} -> {request.target_path}")
    target_path = await asyncio.to_thread(_clone_target, request.target_path)
    result = await get_git_mirror_service().clone_repository(
        owner=request.owner,
        repo=request.repo,
        target_path=target_path,
        branch=request.branch,
        mirror_id=request.mirror_id,
        custom_url=request.custom_url,
        depth=request.depth,
    )
    if "status_code" in result:
        raise HTTPException(status_code=result["status_code"], detail=result["error"])
    return CloneRepositoryResponse(**result)
