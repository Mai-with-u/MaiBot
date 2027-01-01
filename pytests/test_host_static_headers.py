from pathlib import Path
from typing import Dict

from starlette.requests import Request

import asyncio

from src.host.static import static_response


def _make_request(path: str, headers: Dict[str, str] | None = None) -> Request:
    raw_headers = [(k.lower().encode("ascii"), v.encode("ascii")) for k, v in (headers or {}).items()]
    return Request({"type": "http", "method": "GET", "path": path, "headers": raw_headers})


def test_html_responses_include_compatible_csp_and_robots_headers(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<!doctype html><html><body>ok</body></html>", encoding="utf-8")
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "app.js").write_text("console.log('ok');", encoding="utf-8")

    expected_csp = "object-src 'none'; base-uri 'self'; frame-ancestors 'none'"

    html_resp = asyncio.run(static_response(_make_request("/"), tmp_path, "index.html"))
    assert html_resp.headers["Content-Security-Policy"] == expected_csp
    assert html_resp.headers["X-Robots-Tag"] == "noindex, nofollow, noarchive"

    spa_fallback_resp = asyncio.run(static_response(_make_request("/plugins/demo"), tmp_path, "plugins/demo"))
    assert spa_fallback_resp.headers["Content-Security-Policy"] == expected_csp
    assert spa_fallback_resp.headers["X-Robots-Tag"] == "noindex, nofollow, noarchive"

    asset_resp = asyncio.run(static_response(_make_request("/assets/app.js"), tmp_path, "assets/app.js"))
    assert "Content-Security-Policy" not in asset_resp.headers
    assert "X-Robots-Tag" not in asset_resp.headers
