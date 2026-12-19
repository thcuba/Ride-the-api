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

import pytest
from fastapi.testclient import TestClient

from core.server import app


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def test_static_asset_is_served_revalidate(client: TestClient):
    """A /static/ file carries the directive; the content is still the real one."""
    response = client.get("/static/js/dashboard.js")

    assert response.status_code == HTTPStatus.OK
    assert response.headers.get("cache-control") == "no-cache"
    assert "function showToast" not in response.text or "common.js" in response.text


def test_webui_page_is_served_revalidate(client: TestClient):
    """The HTML pages are the same problem: their shell is cached with the assets."""
    response = client.get("/")

    assert response.status_code == HTTPStatus.OK
    assert response.headers.get("cache-control") == "no-cache"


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
