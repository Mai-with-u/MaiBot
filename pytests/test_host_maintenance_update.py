from pathlib import Path

import asyncio

import pytest

from src.common.self_update import LocalState, UpdateCheck
from src.host.config import HostConfig
from src.host.layout import Workspace
from src.host.maintenance import HostMaintenance
from src.host.registry import Registry
from src.host.supervisor import BotSupervisor


def _maintenance(tmp_path: Path) -> HostMaintenance:
    config = HostConfig(anti_crawler_mode="false")
    workspace = Workspace(tmp_path, Registry(tmp_path), config)
    supervisor = BotSupervisor(workspace, public_base_url=config.local_base_url())
    return HostMaintenance(supervisor)


@pytest.mark.parametrize(
    ("behind", "latest", "update_available"),
    [
        (0, "1.4.9", False),
        (1, "1.5.0", True),
    ],
)
def test_package_check_update_reports_update_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, behind: int, latest: str, update_available: bool,
) -> None:
    check = UpdateCheck(
        local=LocalState(version="1.4.9", commit=None, deployment_type="package"),
        latest_commit=latest,
        latest_version=latest,
        behind=behind,
    )
    monkeypatch.setattr("src.common.self_update.check_for_update", lambda _root: check)
    maintenance = _maintenance(tmp_path)

    result = asyncio.run(maintenance.check_update())

    assert result["update_available"] is update_available
    assert result["behind"] == behind
