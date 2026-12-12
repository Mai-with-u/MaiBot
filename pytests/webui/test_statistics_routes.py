from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.services.statistics_service import build_empty_dashboard_statistics
from src.webui.routers import statistics


def test_dashboard_time_ranges(monkeypatch: pytest.MonkeyPatch) -> None:
    load = AsyncMock(return_value=build_empty_dashboard_statistics())
    monkeypatch.setattr(statistics, "get_dashboard_statistics", load)
    app = FastAPI()
    app.include_router(statistics.router)
    with TestClient(app) as client:
        for hours in (24, 168, 720):
            assert client.get("/statistics/dashboard", params={"hours": hours}).status_code == 200
            load.assert_awaited_with(hours=hours)
        assert client.get("/statistics/dashboard", params={"hours": 721}).status_code == 422
        assert client.get("/statistics/summary", params={"hours": 720}).status_code == 422
