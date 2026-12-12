from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import pytest

from src.common import runtime_loop
from src.config.config import config_manager
from src.webui.routers import system


@pytest.mark.parametrize("success", [True, False])
def test_system_reload_awaits_main_loop_result(monkeypatch: pytest.MonkeyPatch, success: bool):
    reload_config = AsyncMock(return_value=success)
    bridge = AsyncMock(wraps=runtime_loop.run_on_main_loop)
    monkeypatch.setattr(config_manager, "reload_config", reload_config)
    monkeypatch.setattr(runtime_loop, "run_on_main_loop", bridge)
    app = FastAPI()
    app.include_router(system.router)
    with TestClient(app) as client:
        response = client.post("/system/reload-config")

    bridge.assert_awaited_once()
    reload_config.assert_awaited_once_with()
    if success:
        assert response.status_code == 200
        assert response.json()["success"] is True
    else:
        assert response.status_code == 500
        assert "配置重载失败" in response.json()["detail"]
