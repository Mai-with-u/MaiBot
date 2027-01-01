from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.webui.routers.plugin import icon_routes, management
from src.webui.routers.plugin.schemas import InstallPluginRequest


class _StopAfterCloneError(RuntimeError):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://cnb.cool/Mai-with-u/plugin-repo/-/git/raw/main/icon.png",
        "https://user@cnb.cool/Mai-with-u/plugin-repo/-/git/raw/main/icon.png",
        "https://cnb.cool:443/Mai-with-u/plugin-repo/-/git/raw/main/icon.png",
        "https://cnb.cool/Mai-with-u/plugin-repo/-/git/raw/main/icon.png?raw=1",
        "https://cnb.cool/Mai-with-u/plugin-repo/-/git/raw/main/icon.png#frag",
        "https://cnb.cool/Mai-with-u/plugin-repo/-/git/raw/main/%5c..%5cicon.png",
    ],
)
async def test_market_icon_rejects_smuggled_or_non_canonical_cnb_urls(url: str) -> None:
    with pytest.raises(HTTPException) as exc_info:
        await icon_routes.get_market_icon(url)
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("repository_url", "expected_custom_url"),
    [
        ("https://github.com/owner/repo", None),
        ("https://evil.example/github.com/owner/repo", "https://evil.example/github.com/owner/repo"),
    ],
)
async def test_clone_branch_checks_exact_github_hostname(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repository_url: str,
    expected_custom_url: Optional[str],
) -> None:
    recorded_custom_urls: list[Optional[str]] = []

    async def fake_clone_repository(*, custom_url: Optional[str] = None, **_kwargs: object) -> None:
        recorded_custom_urls.append(custom_url)
        raise _StopAfterCloneError

    monkeypatch.setattr(management, "update_progress", AsyncMock())
    monkeypatch.setattr(management, "clone_repository", fake_clone_repository)
    monkeypatch.setattr(
        management, "build_plugin_work_path", lambda target, suffix: tmp_path / f"{target.name}{suffix}"
    )

    request = InstallPluginRequest(
        plugin_id="demo-plugin",
        repository_url=repository_url,
        branch="main",
        version=None,
    )
    with pytest.raises(_StopAfterCloneError):
        await management._clone_branch(request, tmp_path / "demo-plugin", None, "demo-plugin")

    assert recorded_custom_urls == [expected_custom_url]
