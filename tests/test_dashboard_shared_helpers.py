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

# Every helper common.js exports on `window` is the single real implementation.
SHARED_HELPERS = (
    "showToast",
    "updateThemeUI",
    "setTheme",
    "fallbackCopyText",
    "copyToClipboard",
    "formatBytes",
    "escapeHtml",
    "escapeJs",
    "showConfirm",
    "showPrompt",
)

# `function NAME(...) {` whose body starts by forwarding to `window.NAME(...)`.
_SELF_FORWARDING = re.compile(
    r"function\s+(?P<name>\w+)\s*\([^)]*\)\s*\{\s*\n\s*return\s+window\.(?P<via>\w+)\s*\(",
)

# `window.NAME = NAME;` re-exporting a declaration, and the top-level declarations
# of a shared helper name (function, const/let/var or class) inside a page script.
_REEXPORT = re.compile(r"^\s*window\.(?P<attr>\w+)\s*=\s*(?P<ident>\w+)\s*;", re.M)
_SCRIPT_TAG = re.compile(r'<script[^>]+src="(/static/js/[^"]+)"')


def _js_files() -> list[Path]:
    return sorted(STATIC_JS.rglob("*.js"))


def _page_scripts() -> list[Path]:
    """Every static script other than common.js itself."""
    return [js for js in _js_files() if js != COMMON_JS]


def _page_js_urls() -> list[str]:
    urls: list[str] = []
    for page in sorted(WEBUI.glob("*.html")):
        urls += [src.split("?")[0] for src in _SCRIPT_TAG.findall(page.read_text(encoding="utf-8"))]
    return [u for u in urls if u != "/static/js/common.js"]


def test_common_js_defines_and_exposes_the_shared_helpers():
    """The real implementations live in common.js: it is the file to keep."""
    content = COMMON_JS.read_text(encoding="utf-8")
    for name in SHARED_HELPERS:
        assert f"function {name}(" in content, f"common.js must define {name}()"
        assert f"window.{name} = {name}" in content, f"common.js must expose {name} on window"


def test_no_page_script_redeclares_or_overrides_a_shared_helper():
    """common.js is loaded first on every page: page scripts must use it, not shadow it.

    dashboard.js, config.js and patterns.js each kept a private copy of a helper
    common.js already provides (escapeHtml, escapeJs, showToast, copyToClipboard,
    fallbackCopyText). Two implementations of the same helper drift apart, and the
    copy assigned to window silently replaced the shared one on the page.
    """
    offenders = []
    for js_file in _page_scripts():
        content = js_file.read_text(encoding="utf-8")
        for name in SHARED_HELPERS:
            if re.search(rf"\bfunction\s+{name}\s*\(", content):
                offenders.append(f"{js_file}: declares function {name}()")
            if re.search(rf"^\s*(?:const|let|var|class)\s+{name}\b", content, re.M):
                offenders.append(f"{js_file}: declares {name}")
            if re.search(rf"window\.{name}\s*=(?!=)", content):
                offenders.append(f"{js_file}: assigns window.{name}")
    assert offenders == [], "shared helpers shadowed outside common.js:\n" + "\n".join(offenders)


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


def test_every_reexport_references_a_declared_name():
    """`window.foo = foo;` only works if `foo` is declared in the same file.

    llm_settings.js defined updateProfileStatusPill as an anonymous function
    assigned directly to window, then "exported" it again at the bottom with
    `window.updateProfileStatusPill = updateProfileStatusPill;`. That line read
    the global property back and assigned it to itself: harmless only by accident,
    and a recurring source of self-referential helpers.
    """
    offenders = []
    for js_file in _page_scripts():
        content = js_file.read_text(encoding="utf-8")
        for match in _REEXPORT.finditer(content):
            attr, ident = match.group("attr"), match.group("ident")
            if attr != ident:
                continue
            declared = re.search(
                rf"\b(?:function|const|let|var|class)\s+{re.escape(ident)}\b", content
            )
            if declared is None:
                line = content.count("\n", 0, match.start()) + 1
                offenders.append(f"{js_file}:{line}: window.{attr} = {ident} has no declaration")
    assert offenders == [], "re-exports of undeclared names found:\n" + "\n".join(offenders)


def test_every_page_loads_common_js_before_any_other_script():
    """The invariant the fix rests on: common.js is already there when page scripts run."""
    pages = sorted(WEBUI.glob("*.html"))
    assert pages, "no webui pages found"
    for page in pages:
        html = page.read_text(encoding="utf-8")
        srcs = [src.split("?")[0] for src in _SCRIPT_TAG.findall(html)]
        if not srcs:
            continue
        assert srcs[0] == "/static/js/common.js", (
            f"{page.name} must load common.js first, got {srcs}"
        )
        assert "/static/js/common.js" in srcs, f"{page.name} loads page scripts without common.js"
        first_common = html.find("/static/js/common.js")
        for other in ("/static/js/dashboard.js", "/static/js/config.js", "/static/js/patterns.js"):
            assert other not in html or first_common < html.index(other), (
                f"{page.name} loads common.js after {other}: the shared helpers would be shadowed"
            )
    loaded = set(_page_js_urls())
    for expected in (
        "/static/js/dashboard.js",
        "/static/js/config.js",
        "/static/js/patterns.js",
        "/static/js/api.js",
    ):
        assert expected in loaded, f"no page loads {expected}"
