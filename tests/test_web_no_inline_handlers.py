"""The web UI contains no inline event handlers (issue #268, ADR 0055).

Inline handlers (``onclick="…"``) are an XSS vector and bypass CSP. All
handlers are bound via ``addEventListener``/delegation; the values live in
``data-*`` attributes. This test scans ``web/`` (without ``vendor/``) and
fails as soon as an ``on*`` attribute with a string value is built in again.
"""

import re

from fabrikant import config

# on*-attribute with a string value: start of line or a space before ``on``, then
# letters, then ``=`` and a quote. Does not match words like
# ``content=`` (no space/start of line before the ``on``).
_INLINE_HANDLER = re.compile(r"(?:^|\s)on[a-z]{2,}=[\"']")


def _web_files() -> list:
    """All JS/HTML files in ``web/`` except ``vendor/`` (third-party code, not our style)."""
    files = []
    for pattern in ("*.js", "*.html"):
        for f in config.WEB_DIR.rglob(pattern):
            if "vendor" in f.parts:
                continue
            files.append(f)
    return files


def test_no_inline_event_handlers_in_web():
    offenders = []
    for f in _web_files():
        src = f.read_text(encoding="utf-8")
        for i, line in enumerate(src.splitlines(), 1):
            if _INLINE_HANDLER.search(line):
                offenders.append(f"{f.name}:{i}: {line.strip()}")
    assert not offenders, "inline event handlers found (issue #268):\n" + "\n".join(offenders)
