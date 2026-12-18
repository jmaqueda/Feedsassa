"""The web panel gives a new feed the same card template as /feeds, allows the
same number of feeds per server, refuses the same sites without feeds, and its
page templates keep template values out of inline JavaScript.

The panel image doesn't include the bot's code, so webapp.feed_rules keeps its
own copy (_new_feed_template) of core.feeds_config.new_feed_template, which the
/feeds add flow uses, and of the feed limit and the refused sites. This catches
them drifting apart. The panel's copies are read from webapp/feed_rules.py's
source, so the test runs in the bot image like the others.

CLAUDE.md: template values never go into inline JavaScript (<script> blocks or
on...= handlers); they go in data- attributes.

Run: python tests/test_panel_template.py /path/to/Tausendsassa
"""
import ast
import re
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))

from core.feeds_config import MAX_FEEDS_PER_GUILD, ended_feed_text, new_feed_template

# The panel's copies of the bot's feed rules.
PANEL_COPIES = REPO / "webapp" / "feed_rules.py"


def panel_function(name, **namespace):
    """Compile one top-level function of webapp/feed_rules.py on its own (the bot
    image has no FastAPI to import the panel with)."""
    tree = ast.parse(PANEL_COPIES.read_text(encoding="utf-8"))
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    exec(compile(ast.Module(body=[node], type_ignores=[]), "webapp/feed_rules.py", "exec"), namespace)
    return namespace[name]


panel_template = panel_function("_new_feed_template")

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


print("new-feed template: panel vs /feeds")
for url in ("https://example.com/feed.xml", "https://bsky.app/profile/bsky.app/rss"):
    for color in (0, 0x3498DB, 0xFF0000):
        mine, theirs = panel_template("News", url, color), new_feed_template("News", url, color)
        check(mine == theirs, "%s, colour %06X: %s" % (
            url, color, "same template" if mine == theirs else "differs: panel %r, bot %r" % (mine, theirs)))

print("sites without feeds: panel vs /feeds")
panel_ended = panel_function("ended_feed_text", Optional=Optional, urlsplit=urlsplit)
for url in ("https://www.reddit.com/r/anime/new.rss", "http://OLD.Reddit.com./r/a.rss", " https://reddit.com/.rss ",
            "https://www.redditstatus.com/history.rss", "https://example.com/feed", "https://[broken/feed", ""):
    mine, theirs = panel_ended(url), ended_feed_text(url)
    check(mine == theirs, "%r: %s" % (url, "refused" if theirs else "allowed") if mine == theirs
          else "%r differs: panel %r, bot %r" % (url, mine, theirs))

print("feeds per server: panel vs /feeds")
tree = ast.parse(PANEL_COPIES.read_text(encoding="utf-8"))
panel_limit = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                   and any(getattr(t, "id", None) == "MAX_FEEDS_PER_GUILD" for t in n.targets))
check(panel_limit == MAX_FEEDS_PER_GUILD == 50,
      "MAX_FEEDS_PER_GUILD: panel %s, bot %s" % (panel_limit, MAX_FEEDS_PER_GUILD))
from core.feeds_config import feed_limit_text
func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "feed_limit_text")
space = {"MAX_FEEDS_PER_GUILD": panel_limit}
exec(compile(ast.Module(body=[func], type_ignores=[]), "webapp/feed_rules.py", "exec"), space)
check(space["feed_limit_text"](50) == feed_limit_text(50),
      "the panel says the same as /feeds at the limit: %s" % space["feed_limit_text"](50))
lock = [n.value.value for n in tree.body if isinstance(n, ast.Assign)
        and any(getattr(t, "id", None) == "LOCK_GUILD_ROW" for t in n.targets)]
from db.repositories.feed_repository import LOCK_GUILD_ROW
check(lock == [LOCK_GUILD_ROW],
      "the panel's create route takes the same lock as the bot's create_feed: %s" % lock)

print("no template values in inline JavaScript")
TEMPLATE_VALUE = re.compile(r"\{\{|\{%")
for page in sorted((REPO / "webapp" / "templates").glob("*.html")):
    html = page.read_text(encoding="utf-8")
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S | re.I)
    handlers = re.findall(r"\son[a-z]+\s*=\s*(\"[^\"]*\"|'[^']*')", html, re.I)
    bad = [s.strip()[:80] for s in scripts + handlers if TEMPLATE_VALUE.search(s)]
    check(not bad, "%s: %s" % (page.name, "clean" if not bad else "template value in JS: %r" % bad))

print(f"\nAll {ok_count} checks passed.")
