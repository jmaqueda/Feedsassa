"""The code holds together: every file compiles, every bot module imports, the
feed cog's parts and its callers agree on its names, the panel only asks the
bot API for routes the bot has, and the files CLAUDE.md lists exist.

The feed cog is one class built from four files (cogs/feeds.py and the
FeedPosting, FeedHealth and FeedWebhooks parts it inherits). They call each
other through `self`, which pyflakes and the imports can't check: a method
renamed in one file but still called by its old name in another only fails
when that line runs. This finds such names without running them.

Run: python tests/test_integrity.py /path/to/Tausendsassa
"""
import ast
import importlib
import re
import sys
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


def python_files(*dirs):
    for d in dirs:
        base = REPO / d
        files = [base] if base.is_file() else sorted(base.rglob("*.py"))
        for f in files:
            if "__pycache__" not in f.parts:
                yield f


def rel(path):
    return path.relative_to(REPO).as_posix()


# ── Every file compiles ──────────────────────────────────────────────
print("every Python file compiles")
CODE_DIRS = ("bot.py", "core", "cogs", "db", "webapp", "deploy", "scripts", "tests")
broken = []
count = 0
for f in python_files(*CODE_DIRS):
    count += 1
    try:
        compile(f.read_text(encoding="utf-8"), rel(f), "exec")
    except SyntaxError as exc:
        broken.append(f"{rel(f)}:{exc.lineno}: {exc.msg}")
check(count > 50 and not broken, f"{count} files compile" if not broken else f"syntax errors: {broken}")

# ── Every bot module imports ─────────────────────────────────────────
print("every bot module imports (the panel's are imported by test_panel_feeds.py)")
# bot.py itself isn't imported: it opens logs/ at import time (it's compiled
# above, and its cog list is read below).
failed = []
modules = [rel(f)[:-3].replace("/", ".") for f in python_files("core", "cogs", "db")
           if f.name != "__init__.py"]
for name in modules:
    try:
        importlib.import_module(name)
    except Exception as exc:  # report every module, not just the first
        failed.append(f"{name}: {type(exc).__name__}: {exc}")
check(not failed, f"{len(modules)} modules import" if not failed else f"import errors: {failed}")

from discord.ext import commands  # noqa: E402

from cogs.feeds import FeedCog  # noqa: E402
from cogs.feeds_health import FeedHealth  # noqa: E402
from cogs.feeds_posting import FeedPosting  # noqa: E402
from cogs.feeds_webhooks import FeedWebhooks  # noqa: E402

print("the cogs bot.py loads")
COGS = next(ast.literal_eval(n.value) for n in ast.parse((REPO / "bot.py").read_text(encoding="utf-8")).body
            if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == "COGS" for t in n.targets))
check("cogs.feeds" in COGS, f"bot.py loads {COGS}")
for ext in COGS:
    mod = importlib.import_module(ext)
    check(callable(getattr(mod, "setup", None)), f"{ext} has the setup() discord.py calls")

# ── The feed cog's names ─────────────────────────────────────────────
print("the feed cog's parts")
PARTS = {"FeedPosting": FeedPosting, "FeedHealth": FeedHealth, "FeedWebhooks": FeedWebhooks}
COG_FILES = ("cogs/feeds.py", "cogs/feeds_posting.py", "cogs/feeds_health.py", "cogs/feeds_webhooks.py")


def own_names(cls):
    return {n for n in vars(cls) if not (n.startswith("__") and n.endswith("__"))}


check(FeedCog.__mro__[1:4] == (FeedPosting, FeedHealth, FeedWebhooks) and issubclass(FeedCog, commands.Cog),
      "FeedCog inherits its three parts and commands.Cog")
named = {"FeedCog": own_names(FeedCog), **{k: own_names(v) for k, v in PARTS.items()}}
clashes = sorted(f"{n} ({a}, {b})" for a in named for b in named if a < b for n in named[a] & named[b])
check(not clashes, "no name is defined in two parts (one would silently hide the other)"
      + (f": {clashes}" if clashes else ""))
cog_base = {n for n in dir(commands.Cog) if not n.startswith("__")}
# FeedCog overrides cog_load and cog_unload on purpose; the parts override nothing.
hidden = sorted(n for k, names in named.items() for n in names & cog_base
                if not (k == "FeedCog" and n in ("cog_load", "cog_unload")))
check(not hidden, "the parts don't replace commands.Cog's own attributes" + (f": {hidden}" if hidden else ""))

# What FeedCog sets on itself in __init__ (state, not methods).
init = next(n for n in ast.parse((REPO / "cogs/feeds.py").read_text(encoding="utf-8")).body
            if isinstance(n, ast.ClassDef) and n.name == "FeedCog")
init = next(m for m in init.body if isinstance(m, ast.FunctionDef) and m.name == "__init__")
STATE = {t.attr for n in ast.walk(init) for t in getattr(n, "targets", [getattr(n, "target", None)])
         if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self"}
check({"bot", "log", "stats", "_feeds_cache", "_webhook_cache"} <= STATE, f"FeedCog.__init__ sets {sorted(STATE)}")


def resolves(name):
    return hasattr(FeedCog, name) or name in STATE


missing = []
for path in COG_FILES:
    tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self"
                and isinstance(node.ctx, ast.Load) and not resolves(node.attr)):
            missing.append(f"{path}:{node.lineno} self.{node.attr}")
check(not missing, "every self.<name> the four files use is FeedCog's" + (f": {missing}" if missing else ""))

# Code outside the cog that holds it: `self.cog` in the /feeds views and modals,
# `cog = bot.get_cog("FeedCog")` in the bot API and the server list.
print("code that uses the feed cog")
CALLERS = {"core/feeds_dashboard.py": "self.cog", "core/feeds_add.py": "self.cog",
           "core/api_server.py": "cog", "core/bot_servers.py": "cog"}
missing, used = [], 0
for path, holder in CALLERS.items():
    for node in ast.walk(ast.parse((REPO / path).read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Attribute):
            continue
        v = node.value
        held = (ast.unparse(v) == holder) if holder == "self.cog" else (isinstance(v, ast.Name) and v.id == holder)
        if held:
            used += 1
            if not resolves(node.attr):
                missing.append(f"{path}:{node.lineno} {holder}.{node.attr}")
check(used > 20 and not missing, f"all {used} uses name something FeedCog has" + (f": {missing}" if missing else ""))
check(any(f'get_cog("{FeedCog.__name__}")' in (REPO / p).read_text(encoding="utf-8")
          for p in ("core/api_server.py", "core/bot_servers.py")) and FeedCog.__cog_name__ == "FeedCog",
      "the cog is still found by its name, FeedCog")

print("FeedCog.<name> in the docs and comments")
mentioned = set()
for path in ["CLAUDE.md", "README.md", "DEPLOY.md"] + [rel(f) for f in python_files("bot.py", "core", "cogs", "db",
                                                                                  "webapp", "tests")]:
    p = REPO / path
    if p.exists():
        mentioned |= {(path, m) for m in re.findall(r"\bFeedCog\.([A-Za-z_]\w*)", p.read_text(encoding="utf-8"))}
gone = sorted(f"{p}: FeedCog.{m}" for p, m in mentioned if not resolves(m) and m not in ("__new__",))
check(len(mentioned) > 20 and not gone, f"{len(mentioned)} mentions, each names something FeedCog has"
      + (f": {gone}" if gone else ""))

# ── What /feeds saves, and the columns update_feed accepts ───────────
print("what /feeds saves is what the repository accepts")
from db.repositories.feed_repository import FeedRepository  # noqa: E402

schema = (REPO / "db/schema.sql").read_text(encoding="utf-8")
table = schema.split("CREATE TABLE IF NOT EXISTS feeds (", 1)[1].split(");", 1)[0]
columns = {line.split()[0] for line in table.splitlines()
           if line.strip() and not line.strip().startswith(("UNIQUE", "PRIMARY", "FOREIGN", "--"))}
allowed = FeedRepository.UPDATABLE_COLUMNS
check(allowed <= columns and not allowed & {"id", "guild_id", "webhook_url", "failure_count", "created_at"},
      f"UPDATABLE_COLUMNS are feeds columns, and not its id, server, webhook URL or health: {sorted(allowed)}")


def dict_keys(node, func):
    """The keys of a dict literal, or of the dict a name was set to in func."""
    if isinstance(node, ast.Name):
        found = [n.value for n in ast.walk(func) if isinstance(n, ast.Assign)
                 for t in n.targets if isinstance(t, ast.Name) and t.id == node.id]
        return set().union(*(dict_keys(v, func) for v in found)) if found else {"?" + node.id}
    if isinstance(node, ast.Dict):
        return {k.value if isinstance(k, ast.Constant) else "?" for k in node.keys}
    return {"?"}


sent = set()
for path in ("core/feeds_dashboard.py", "core/feeds_add.py", "cogs/feeds.py", "core/api_server.py"):
    tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
    for func in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        for call in (n for n in ast.walk(func) if isinstance(n, ast.Call)):
            if isinstance(call.func, ast.Attribute) and call.func.attr == "update_feed" \
                    and ast.unparse(call.func.value) in ("self.cog", "self", "cog") and len(call.args) >= 3:
                sent |= dict_keys(call.args[2], func)
# FeedCog.update_feed adds the template's colour as "color".
sent.add("color")
check(len(sent) >= 6 and sent <= allowed, f"every key /feeds saves is allowed: {sorted(sent)}"
      + (f"; refused: {sorted(sent - allowed)}" if not sent <= allowed else ""))

# ── The panel and the bot API ────────────────────────────────────────
print("the panel asks the bot API only for routes it has")


def shape(path):
    """'/api/bot/guild/{guild_id}/admin/{x}' -> '/api/bot/guild/{}/admin/{}'"""
    return re.sub(r"\{[^/]*\}", "{}", path)


routes = set()
for node in ast.walk(ast.parse((REPO / "core/api_server.py").read_text(encoding="utf-8"))):
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("add_get", "add_post") and node.args and isinstance(node.args[0], ast.Constant)):
        routes.add(("GET" if node.func.attr == "add_get" else "POST", shape(node.args[0].value)))
calls = set()
for f in python_files("webapp"):
    for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.args:
            method = {"_bot_api_get": "GET", "_fetch_bot_api": "GET", "_post_bot_api": "POST"}.get(node.func.id)
            arg = node.args[0] if method else None
            if isinstance(arg, ast.JoinedStr):  # f"/api/bot/x/{a}" -> /api/bot/x/{}
                text = "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in arg.values)
                calls.add((method, shape(text), rel(f)))
            elif isinstance(arg, ast.Constant):
                calls.add((method, shape(arg.value), rel(f)))
            # (a plain name is one helper passing its `path` on to another)
check(len(calls) >= 4, f"found the panel's {len(calls)} bot API calls")
unknown = sorted(f"{m} {p} ({where})" for m, p, where in calls if (m, p) not in routes)
check(not unknown, "each one is a route of core/api_server.py" + (f": {unknown}" if unknown else ""))

# ── CLAUDE.md's layout ───────────────────────────────────────────────
print("the files CLAUDE.md lists exist")
claude = (REPO / "CLAUDE.md").read_text(encoding="utf-8")
layout = claude.split("## Layout", 1)[1].split("```", 2)[1]
listed = {m for line in layout.splitlines()
          for m in re.findall(r"^((?:[\w.-]+/)*[\w.-]+(?:\.\w+|/))(?=\s|,|$)", line)}
listed |= set(re.findall(r",\s*((?:[\w-]+/)+[\w.-]+\.\w+)", layout))
absent = sorted(p for p in listed if not (REPO / p).exists())
check(len(listed) > 30 and not absent, f"{len(listed)} paths, all present" + (f"; missing: {absent}" if absent else ""))

print(f"\nALL PASSED ({ok_count} checks)")
