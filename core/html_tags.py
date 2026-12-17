"""Tags in web pages and feed texts, read in one pass.

A feed's author writes these texts and picks the pages, up to megabytes of
them, and while a pattern runs nothing else in the bot does. One like
<img[^>]+src= starts over at every "<img", so a text made for it takes hours.
Use tags() and attributes() instead of such patterns.
"""
from __future__ import annotations

import re
from typing import Iterator

TAG_MAX = 10_000  # characters read of one tag

# A name is tried from its first letter only, or one very long word would take
# time growing with the square of its length.
_ATTR_RE = re.compile(r"""(?<![\w:-])([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")


def tags(text: str, names: str) -> Iterator[str]:
    """Every <name ...> tag in order, up to its ">" (a last one may lack it).
    `names`: one tag name, or several with "|" between them."""
    opening = re.compile(rf"<(?:{names})\b", re.IGNORECASE)
    end = 0
    while end != -1 and (start := opening.search(text, end)):
        end = text.find(">", start.end())
        stop = len(text) if end == -1 else end + 1
        yield text[start.start():min(stop, start.start() + TAG_MAX)]


def attributes(tag: str) -> dict[str, str]:
    """A tag's attributes, names in lower case, values as written."""
    return {name.lower(): a or b or c for name, a, b, c in _ATTR_RE.findall(tag)}
