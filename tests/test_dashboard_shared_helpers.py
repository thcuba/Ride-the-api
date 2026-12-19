"""Regression: a shared dashboard helper must not end up calling itself.

``common.js`` (loaded first on every page) defines ``showToast``,
``copyToClipboard`` and ``fallbackCopyText`` and exposes each one on ``window``.
``dashboard.js`` is loaded *after* it on the same page and used to re-declare the
same three names as forwarding wrappers plus the matching
``window.<name> = <name>`` assignment. The wrapper resolved ``window.<name>`` to
itself, so every toast and every clipboard copy died with

    RangeError: Maximum call stack size exceeded

The LLM profile Test button calls ``showToast`` to announce its success, inside
the same ``try`` that reports the outcome: the RangeError was caught and rendered
as ``Test failed: Maximum call stack size exceeded`` for a request the provider
had answered correctly (200 "Test passed: got a response"). No server log line
exists for it, because the server did nothing wrong.
"""

from __future__ import annotations

import re
from pathlib import Path

WEBUI = Path("webui")
STATIC_JS = WEBUI / "static" / "js"
COMMON_JS = STATIC_JS / "common.js"
DASHBOARD_JS = STATIC_JS / "dashboard.js"

SHARED_HELPERS = ("showToast", "copyToClipboard", "fallbackCopyText")

# `function NAME(...) {` whose body starts by forwarding to `window.NAME(...)`.
_SELF_FORWARDING = re.compile(
    r"function\s+(?P<name>\w+)\s*\([^)]*\)\s*\{\s*\n\s*return\s+window\.(?P<via>\w+)\s*\(",
)


def _js_files() -> list[Path]:
    return sorted(STATIC_JS.rglob("*.js"))


def test_common_js_defines_and_exposes_the_shared_helpers():
    """The real implementations live in common.js: it is the file to keep."""
    content = COMMON_JS.read_text(encoding="utf-8")
    for name in SHARED_HELPERS:
        assert f"function {name}(" in content, f"common.js must define {name}()"
        assert f"window.{name} = {name}" in content, f"common.js must expose {name} on window"


def test_dashboard_js_does_not_redeclare_the_shared_helpers():
    """dashboard.js must use the common.js helpers, not shadow them."""
    content = DASHBOARD_JS.read_text(encoding="utf-8")
    for name in SHARED_HELPERS:
        assert f"function {name}(" not in content, (
            f"dashboard.js re-declares {name}(): common.js already defines it and the "
            "duplicate is what turned the forwarding wrapper into infinite recursion"
        )
        assert f"window.{name} = {name}" not in content, (
            f"dashboard.js re-assigns window.{name} to its own declaration, so the name "
            "resolves to itself and every call overflows the stack"
        )


def test_no_script_shadows_a_window_helper_with_itself():
    """Any `function f(){ return window.f(...) }` + `window.f = f` is a stack overflow."""
    offenders = []
    for js_file in _js_files():
        content = js_file.read_text(encoding="utf-8")
        for match in _SELF_FORWARDING.finditer(content):
            name, via = match.group("name"), match.group("via")
            if name == via and f"window.{name} = {name}" in content:
                offenders.append(f"{js_file}: {name}() forwards to window.{name} and reassigns it")
    assert offenders == [], "self-referential helper wrappers found:\n" + "\n".join(offenders)


def test_every_page_loading_dashboard_js_loads_common_js_first():
    """The invariant the fix rests on: common.js is already there when dashboard.js runs."""
    pages = sorted(WEBUI.glob("*.html"))
    assert pages, "no webui pages found"
    loading_dashboard = []
    for page in pages:
        html = page.read_text(encoding="utf-8")
        if "/static/js/dashboard.js" not in html:
            continue
        loading_dashboard.append(page.name)
        assert "/static/js/common.js" in html, f"{page} loads dashboard.js without common.js"
        assert html.index("/static/js/common.js") < html.index("/static/js/dashboard.js"), (
            f"{page} loads common.js after dashboard.js: the shared helpers would be missing"
        )
    assert "dashboard.html" in loading_dashboard, "dashboard.html must load dashboard.js"
