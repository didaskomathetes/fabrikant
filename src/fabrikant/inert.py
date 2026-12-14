"""Making untrusted text inert in a comment on a code host.

The rules follow what GitHub's renderer actually does, not Python's idea of a word:
any character but an ASCII letter or digit may precede a mention (``é@x``, ``_@x_``,
``.@x``), and an entity that decodes to ``@`` mentions like the character itself.
A zero-width space breaks a token without changing what people read.
"""

from __future__ import annotations

import re

ZWSP = "\u200b"
#: Regex source of an ``@`` that can start a mention (an e-mail address has a letter or digit before it).
MENTION_AT = r"(?<![A-Za-z0-9])@"
_AT_ENTITY_RE = re.compile(r"&(?=(?:commat|#0*64|#[xX]0*40);)")


def defuse_at_entities(text: str) -> str:
    """``&commat;``, ``&#64;`` and ``&#x40;`` stay literal text instead of becoming a mentioning ``@``."""
    return _AT_ENTITY_RE.sub("&" + ZWSP, text)
