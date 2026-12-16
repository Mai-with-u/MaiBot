from fastapi import APIRouter

from src.config.config import MMC_VERSION
from src.webui.services.git_mirror_service import check_git_installed

from .schemas import GitStatusResponse, VersionResponse
from .support import parse_version

router = APIRouter()


@router.get("/version", response_model=VersionResponse)
def get_maimai_version() -> VersionResponse:
    major, minor, patch = parse_version(MMC_VERSION)
    return VersionResponse(version=MMC_VERSION, version_major=major, version_minor=minor, version_patch=patch)


@router.get("/git-status", response_model=GitStatusResponse)
def check_git_status() -> GitStatusResponse:
    return GitStatusResponse(**check_git_installed())
