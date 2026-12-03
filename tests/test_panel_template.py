"""The web panel gives a new feed the same card template as /feeds.

The panel image doesn't include the bot's code, so webapp.main keeps its own
copy (_new_feed_template) of core.feeds_config's templates. This catches the
two drifting apart. The panel's function is read from webapp/main.py's source,
so the test runs in the bot image like the others.

Run: python tests/test_panel_template.py /path/to/Tausendsassa
"""
import ast
import sys
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))

from core.feeds_config import (create_bluesky_embed_template, create_standard_embed_template,
                               is_bluesky_feed_url)


def panel_function(name):
    """Compile one top-level function of webapp/main.py on its own (the bot image
    has no FastAPI to import the module with)."""
    tree = ast.parse((REPO / "webapp" / "main.py").read_text(encoding="utf-8"))
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    namespace = {}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "webapp/main.py", "exec"), namespace)
    return namespace[name]


new_feed_template = panel_function("_new_feed_template")

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


def bot_template(name, url, color):
    """What the /feeds add flow (core.feeds_add) saves for a new feed."""
    make = create_bluesky_embed_template if is_bluesky_feed_url(url) else create_standard_embed_template
    tpl = make(name, color)
    tpl["cv2"] = True
    return tpl


print("new-feed template: panel vs /feeds")
for url in ("https://example.com/feed.xml", "https://bsky.app/profile/bsky.app/rss"):
    for color in (0, 0x3498DB, 0xFF0000):
        mine, theirs = new_feed_template("News", url, color), bot_template("News", url, color)
        check(mine == theirs, "%s, colour %06X: %s" % (
            url, color, "same template" if mine == theirs else "differs: panel %r, bot %r" % (mine, theirs)))

print(f"\nAll {ok_count} checks passed.")
