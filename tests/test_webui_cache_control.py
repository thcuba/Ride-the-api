"""The Web UI must not run yesterday's JavaScript after a deploy.

``dashboard.html`` pins the same ``?v=<date>`` on every script and that date is not
bumped on every edit, so the URL of an asset is identical before and after a change.
Served without a ``Cache-Control`` directive the browser applies heuristic caching and
keeps the copy it already has: a fix that landed in ``main`` and on the box was still
invisible until a hard reload (the LLM profile Test button kept showing the old
"Test failed: Maximum call stack size exceeded" while the served file was already
correct).

``no-cache`` is the directive that says *revalidate before use* -- not "do not store":
StaticFiles answers 304 Not Modified on the ETag when the file is unchanged, so the
revalidation costs one conditional request, and a changed file is picked up at once.
"""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from core.server import app

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def test_static_asset_is_served_revalidate(client: TestClient):
    """A /static/ file carries the directive and its content is the file on disk."""
    response = client.get("/static/js/dashboard.js")

    assert response.status_code == HTTPStatus.OK
    assert response.headers.get("cache-control") == "no-cache"
    on_disk = (ROOT / "webui" / "static" / "js" / "dashboard.js").read_bytes().decode("utf-8")
    assert response.text == on_disk
    assert "async function errorFrom" in response.text


@pytest.mark.parametrize(
    "path",
    [
        "/static/app.css",
        "/static/js/common.js",
        "/static/js/patterns.js",
        "/static/js/config.js",
    ],
)
def test_every_static_asset_is_served_revalidate(client: TestClient, path: str):
    """Not only dashboard.js: every static file, on GET and HEAD, is revalidated."""
    for method in ("GET", "HEAD"):
        response = client.request(method, path)

        assert response.status_code == HTTPStatus.OK, f"{method} {path}"
        assert response.headers.get("cache-control") == "no-cache", f"{method} {path}"
        assert response.headers.get("x-content-type-options") == "nosniff"


@pytest.mark.parametrize("path", ["/", "/patterns", "/patterns/dev-123", "/config", "/options"])
def test_webui_pages_are_served_revalidate(client: TestClient, path: str):
    """The HTML pages are the same problem: their shell is cached with the assets."""
    response = client.get(path)

    assert response.status_code == HTTPStatus.OK, path
    assert response.headers.get("cache-control") == "no-cache", path


def test_unchanged_asset_still_answers_304(client: TestClient):
    """Revalidation must not turn into a full download on every page load."""
    first = client.get("/static/js/dashboard.js")
    etag = first.headers.get("etag")
    assert etag, "StaticFiles must send an ETag for the conditional request to work"

    second = client.get("/static/js/dashboard.js", headers={"If-None-Match": etag})

    assert second.status_code == HTTPStatus.NOT_MODIFIED
    assert second.headers.get("cache-control") == "no-cache"


def test_api_responses_are_left_alone(client: TestClient):
    """The directive is for Web UI assets only: /api/* keeps whatever it says itself."""
    response = client.get("/api/config")

    assert response.status_code in (
        HTTPStatus.OK,
        HTTPStatus.UNAUTHORIZED,
        HTTPStatus.FORBIDDEN,
        HTTPStatus.SERVICE_UNAVAILABLE,
    )
    assert response.headers.get("cache-control") != "no-cache"
