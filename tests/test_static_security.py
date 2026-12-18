"""Security checks read from the code and the deployment files, without running
the bot: the kind of rules a security linter (Bandit) and a secret scanner
(Gitleaks) apply, plus this project's own invariants from CLAUDE.md.

- No risky calls: eval/exec, pickle, YAML's unsafe loader, a shell, disabled
  TLS checks, asserts as checks, `random` for secrets, HTTP requests without a
  timeout.
- SQL takes its values as parameters ($1, $2): only three reviewed helpers
  build query text, and update_feed accepts only known column names.
- Log lines don't print a value whose name says it's secret.
- No tokens, webhook URLs with their token, or private keys in the
  repository's files (the ones git would track; .env is never opened).
  A finding names the file, line and kind, never the value.
- .env.example holds placeholders only; .env, backups, logs and data are
  ignored by git and Docker.
- Containers run as a non-root user, the bot and panel without capabilities
  and with no-new-privileges, the panel binds to 127.0.0.1 only, nothing is
  privileged, every image (base images, Compose, CI) is pinned by digest,
  libraries are pinned with hashes that pip checks, and Compose refuses to
  start without the secrets.
- The CI workflow's token is read-only, no untrusted text reaches a shell,
  and its actions are pinned to commit SHAs (Dependabot updates them).
- Templates escape everything except the legal pages' own HTML.

Run: python tests/test_static_security.py /path/to/Tausendsassa
"""
import ast
import asyncio
import base64
import fnmatch
import math
import os
import re
import sys
from collections import Counter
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


def rel(path):
    return path.relative_to(REPO).as_posix()


def text(path):
    return (REPO / path).read_text(encoding="utf-8")


APP_DIRS = ("bot.py", "core", "cogs", "db", "webapp", "deploy", "scripts")


def app_files():
    for d in APP_DIRS:
        base = REPO / d
        for f in ([base] if base.is_file() else sorted(base.rglob("*.py"))):
            if "__pycache__" not in f.parts:
                yield f


TREES = {rel(f): ast.parse(f.read_text(encoding="utf-8")) for f in app_files()}


def calls(tree):
    return (n for n in ast.walk(tree) if isinstance(n, ast.Call))


def keyword(call, name):
    return next((k.value for k in call.keywords if k.arg == name), None)


def is_const(node, value):
    return isinstance(node, ast.Constant) and node.value is value


def report(found):
    return "" if not found else ": " + "; ".join(found[:15])


# ── Risky calls ──────────────────────────────────────────────────────
print("no risky calls in the bot, panel and setup code")
found = {k: [] for k in ("eval", "deserialize", "shell", "tls", "tmp", "random", "assert", "timeout")}
DESERIALIZERS = {"pickle", "cPickle", "marshal", "shelve", "dill", "jsonpickle"}
for path, tree in TREES.items():
    for node in ast.walk(tree):
        where = f"{path}:{getattr(node, 'lineno', '?')}"
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            if any(n.split(".")[0] in DESERIALIZERS for n in names):
                found["deserialize"].append(where)
            if any(n.split(".")[0] == "random" for n in names):
                found["random"].append(where)
        elif isinstance(node, ast.Assert):
            found["assert"].append(where)
        elif isinstance(node, ast.Attribute) and ast.unparse(node) in ("ssl.CERT_NONE", "ssl._create_unverified_context"):
            found["tls"].append(where)
        elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Attribute) and t.attr == "check_hostname"
                                                  for t in node.targets) and is_const(node.value, False):
            found["tls"].append(where)
        elif isinstance(node, ast.Call):
            name = ast.unparse(node.func)
            if name in ("eval", "exec", "builtins.eval", "builtins.exec"):
                found["eval"].append(where)
            if name.split(".")[-1] in ("load", "unsafe_load", "full_load") and name.startswith("yaml."):
                loader = keyword(node, "Loader")
                if name != "yaml.load" or loader is None or "Safe" not in ast.unparse(loader):
                    found["deserialize"].append(where)
            if is_const(keyword(node, "shell"), True) or name in ("os.system", "os.popen") \
                    or name.startswith(("os.exec", "os.spawn")):
                found["shell"].append(where)
            # requests' verify=False and aiohttp's ssl=False turn certificate checks off.
            if is_const(keyword(node, "verify"), False) or is_const(keyword(node, "ssl"), False):
                found["tls"].append(where)
            if name == "tempfile.mktemp":
                found["tmp"].append(where)
            if (name.startswith("requests.") and name.split(".")[-1] in
                    ("get", "post", "put", "patch", "delete", "head", "options", "request")) \
                    or name in ("urllib.request.urlopen", "urlopen"):
                if keyword(node, "timeout") is None:
                    found["timeout"].append(where)
check(not found["eval"], "no eval() or exec()" + report(found["eval"]))
check(not found["deserialize"], "no pickle, marshal or shelve, and YAML only with a safe loader"
      + report(found["deserialize"]))
check(not found["shell"], "no shell: no shell=True, os.system or os.popen" + report(found["shell"]))
check(not found["tls"], "certificate checks are never turned off (verify=False, ssl=False, CERT_NONE)"
      + report(found["tls"]))
check(not found["tmp"], "no tempfile.mktemp (a race: another process can take the name)" + report(found["tmp"]))
check(not found["random"], "no `random` module (secrets come from `secrets`)" + report(found["random"]))
check(not found["assert"], "no assert as a check (python -O removes them)" + report(found["assert"]))
check(not found["timeout"], "every requests/urlopen call has a timeout (Bandit B113)" + report(found["timeout"]))

# ── SQL ──────────────────────────────────────────────────────────────
print("SQL takes its values as parameters")
SQL_METHODS = {"execute", "executemany", "fetch", "fetchrow", "fetchval"}
# Helpers that build query text, and why that's safe. Anything else that does
# must be reviewed and added here, or use $1, $2 parameters.
BUILDS_SQL = {
    ("db/repositories/base.py", "exists"): "callers pass a fixed subquery",
    ("db/repositories/base.py", "count"): "callers pass a fixed table and condition (checked below)",
    ("db/repositories/feed_repository.py", "update_feed"): "column names from UPDATABLE_COLUMNS only",
}


def module_constants(tree):
    """UPPER_CASE names the module sets or imports (fixed SQL such as LOCK_GUILD_ROW)."""
    names = {t.id for n in tree.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
    names |= {a.asname or a.name for n in tree.body if isinstance(n, ast.ImportFrom) for a in n.names}
    return {n for n in names if n.isupper()}


def safe_sql(node, func, consts):
    """Is this query text fixed: string literals, module constants, or the
    function's own parameter (a wrapper passing its caller's query on)?"""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.JoinedStr):
        return all(isinstance(v, ast.Constant) or (isinstance(v.value, ast.Name) and v.value.id in consts)
                   for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return safe_sql(node.left, func, consts) and safe_sql(node.right, func, consts)
    if isinstance(node, ast.Name):
        if node.id in consts or node.id in {a.arg for a in func.args.args}:
            return True
        sources = [n.value for n in ast.walk(func) if isinstance(n, ast.Assign)
                   for t in n.targets if isinstance(t, ast.Name) and t.id == node.id]
        return bool(sources) and all(safe_sql(s, func, consts) for s in sources)
    return False


queries, building = 0, []
for path, tree in TREES.items():
    if not path.startswith(("db/", "webapp/", "core/", "cogs/")):
        continue
    consts = module_constants(tree)
    for func in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        for call in calls(func):
            if not (isinstance(call.func, ast.Attribute) and call.func.attr in SQL_METHODS and call.args):
                continue
            q = call.args[0]
            looks_sql = isinstance(q, (ast.Constant, ast.JoinedStr)) and re.search(
                r"\b(SELECT|INSERT|UPDATE|DELETE|WITH)\b", ast.unparse(q), re.I)
            if not looks_sql and not isinstance(q, (ast.Name, ast.BinOp)):
                continue
            queries += 1
            if not safe_sql(q, func, consts) and (path, func.name) not in BUILDS_SQL:
                building.append(f"{path}:{call.lineno} in {func.name}()")
check(queries > 50 and not building, f"{queries} queries: none builds its text from values" + report(building))

count_calls = [c for c in calls(TREES["db/repositories/feed_repository.py"]) if ast.unparse(c.func) == "self.count"]
check(count_calls and all(isinstance(a, ast.Constant) for c in count_calls for a in c.args[:2]),
      "count() gets a fixed table and condition from every caller")

from db.repositories.feed_repository import FeedRepository  # noqa: E402


class FakePool:
    """Records the SQL instead of running it."""
    def __init__(self):
        self.sql = []

    def acquire(self):
        pool = self

        class Conn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def fetchrow(self, query, *args):
                pool.sql.append((query, args))
                return None

            async def execute(self, query, *args):
                pool.sql.append((query, args))
                return "DELETE 0"
        return Conn()


async def sql_tests():
    repo = FeedRepository.__new__(FeedRepository)
    repo.pool = FakePool()
    for bad in ({"webhook_url": "x"}, {"guild_id": 1}, {"name = 'x', guild_id": 1}):
        try:
            await repo.update_feed(5, **bad)
            refused = False
        except ValueError:
            refused = True
        check(refused and not repo.pool.sql, f"update_feed refuses {sorted(bad)} and runs nothing")
    await repo.update_feed(5, name="n'; DROP TABLE feeds; --", enabled=False)
    query, args = repo.pool.sql[-1]
    check("DROP" not in query and args[0] == "n'; DROP TABLE feeds; --" and args[-1] == 5,
          "an allowed update sends its values as parameters, not in the SQL")
    await repo.cleanup_old_entries(1, days=7)
    query, args = repo.pool.sql[-1]
    check("$2" in query and args == (1, 7), "cleanup_old_entries passes the age as a parameter")
    try:
        await repo.cleanup_old_entries(1, days="7'; DROP TABLE feeds; --")
        refused = False
    except ValueError:
        refused = True
    check(refused, "and refuses an age that isn't a number")


asyncio.run(sql_tests())

# ── Secrets in log lines ─────────────────────────────────────────────
print("log lines don't print secrets")
SECRET_NAME = re.compile(r"token|secret|passw|webhook_url|cookie|authorization|api_key|credential", re.I)
LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
# Reviewed log lines whose value only has a secret-sounding name, and why.
LOGS_REVIEWED = {
    ("webapp/routes/auth.py", "token_resp"): "Discord's refusal (status and error text), never a token",
}


def named_values(node):
    """The names and attributes a log call prints. In `'set' if x else 'not
    set'` only the result is printed, never x."""
    if isinstance(node, ast.IfExp):
        yield from named_values(node.body)
        yield from named_values(node.orelse)
        return
    if isinstance(node, (ast.JoinedStr, ast.FormattedValue, ast.Call, ast.BinOp, ast.Tuple)):
        for child in ast.iter_child_nodes(node):
            yield from named_values(child)
        return
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            yield n.id
        elif isinstance(n, ast.Attribute):
            yield n.attr
        elif isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, str):
            yield n.slice.value


leaks, logged = [], 0
for path, tree in TREES.items():
    for call in calls(tree):
        name = ast.unparse(call.func)
        is_log = (isinstance(call.func, ast.Attribute) and call.func.attr in LOG_METHODS
                  and re.search(r"log", ast.unparse(call.func.value), re.I)) or name == "print"
        if not is_log:
            continue
        logged += 1
        args = list(call.args) + [k.value for k in call.keywords if k.arg not in ("exc_info", "extra")]
        for arg in args:
            bad = [v for v in named_values(arg) if SECRET_NAME.search(v) and (path, v) not in LOGS_REVIEWED]
            if bad:
                leaks.append(f"{path}:{call.lineno} {bad}")
check(logged > 200 and not leaks, f"{logged} log calls: none prints a token, secret, password, cookie or "
      f"webhook URL" + report(leaks))

# ── Secrets in the repository's files ────────────────────────────────
print("no secrets in the repository's files")


def ignore_rules():
    rules = []
    for line in text(".gitignore").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            rules.append((line.startswith("!"), line.lstrip("!")))
    return rules


IGNORE = ignore_rules()


def ignored(relpath, is_dir):
    """.gitignore's verdict, for the simple patterns it uses (last match wins)."""
    hit = False
    for negated, pattern in IGNORE:
        p = pattern.rstrip("/")
        if pattern.endswith("/") and not is_dir:
            continue
        matched = fnmatch.fnmatch(relpath, p.lstrip("/")) if "/" in p else fnmatch.fnmatch(relpath.rsplit("/", 1)[-1], p)
        if matched:
            hit = not negated
    return hit


def never_open(name):
    # A real .env is never read, whatever .gitignore says.
    return (name == ".env" or name.startswith(".env.")) and name != ".env.example"


def repo_files():
    for root, dirs, files in os.walk(REPO):
        here = Path(root)
        dirs[:] = [d for d in dirs if d != ".git" and not ignored(rel(here / d), True)]
        for name in files:
            path = here / name
            if not never_open(name) and not ignored(rel(path), False):
                yield path


def snowflake(segment):
    """A Discord token's first part is a user ID (digits) in base64."""
    try:
        decoded = base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)).decode("ascii")
    except Exception:
        return False
    return decoded.isdigit() and 17 <= len(decoded) <= 20


PLACEHOLDER = re.compile(r"^your_\w*_here$|example|placeholder|changeme|dummy|x{6,}", re.I)


def random_looking(value):
    if PLACEHOLDER.search(value):
        return False
    counts = Counter(value)
    entropy = -sum(c / len(value) * math.log2(c / len(value)) for c in counts.values())
    classes = sum(bool(re.search(p, value)) for p in (r"[a-z]", r"[A-Z]", r"\d"))
    return entropy > 3.5 and classes >= 2 and not re.fullmatch(r"[a-z_]+", value)


SECRET_RULES = [
    ("Discord bot token", re.compile(r"[A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6,7}\.[A-Za-z0-9_-]{27,40}"),
     lambda m: snowflake(m.group(0).split(".")[0])),
    ("Discord webhook URL with its token",
     re.compile(r"discord(?:app)?\.com/api/(?:v\d+/)?webhooks/\d{17,20}/[A-Za-z0-9_-]{60,}"), None),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), None),
    ("Cloudflare tunnel token", re.compile(r"eyJhIjoi[A-Za-z0-9+/=_-]{60,}"), None),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{60,})\b"), None),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), None),
    ("secret value written out",
     re.compile(r"\b[A-Za-z0-9_]*(?:TOKEN|SECRET|PASSWORD|API_KEY)[A-Za-z0-9_]*[\"']?\s*[=:]\s*[\"']([A-Za-z0-9+/_\-]{20,})[\"']"
                r"|^\s*[A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|API_KEY)[A-Z0-9_]*=([A-Za-z0-9+/_\-]{20,})\s*$", re.M),
     lambda m: random_looking(m.group(1) or m.group(2))),
]

scanned, hits = 0, []
for path in repo_files():
    try:
        data = path.read_bytes()
    except OSError:
        continue
    if b"\0" in data[:8192] or len(data) > 5_000_000:
        continue  # pictures and other binary files
    scanned += 1
    body = data.decode("utf-8", errors="replace")
    for kind, pattern, confirm in SECRET_RULES:
        for m in pattern.finditer(body):
            if confirm is None or confirm(m):
                hits.append(f"{rel(path)}:{body.count(chr(10), 0, m.start()) + 1} ({kind})")
check(scanned > 100, f"scanned {scanned} files git would track (.env and ignored files skipped)")
check(not hits, "no tokens, webhook URLs, private keys or written-out secrets" + report(hits))

# The scanner itself, on made-up values built here (none is in a file).
fake_id = base64.urlsafe_b64encode(b"1577116012808114319").decode().rstrip("=")
samples = {
    "Discord bot token": f"{fake_id}.GaBcDe.{'x' * 6}Q2w3E4r5T6y7U8i9O0pAsDfG",
    "Discord webhook URL with its token": "https://discord.com/api/webhooks/1577124252744687656/" + "aB3_" * 17,
    "secret value written out": "BOT_API_SECRET=" + "f3A9kQ2mZ7xW1pL8vB4nR6tY0cH5jD2s",
}
for kind, sample in samples.items():
    pattern, confirm = next((p, c) for k, p, c in SECRET_RULES if k == kind)
    m = pattern.search(sample)
    check(m and (confirm is None or confirm(m)), f"the scanner finds a made-up {kind}")
for harmless in ("DISCORD_TOKEN=your_discord_bot_token_here", "DISCORD_TOKEN=dummy.dummy.dummy",
                 "DISCORD_CLIENT_SECRET=your_discord_oauth2_secret_here",
                 "BOT_API_SECRET=", "token_hex(32)"):
    check(not any(p.search(harmless) and (c is None or c(p.search(harmless))) for _, p, c in SECRET_RULES),
          f"and leaves {harmless!r} alone")
check(never_open(".env") and never_open(".env.production") and not never_open(".env.example")
      and ignored(".env", False) and ignored("backups", True) and not ignored(".env.example", False),
      "the scanner never opens .env, and reads .gitignore like git does")

# ── .env.example and ignore files ────────────────────────────────────
print(".env.example has placeholders only, and secret files are ignored")
example = dict(re.findall(r"^([A-Z0-9_]+)=(.*)$", text(".env.example"), re.M))
secret_keys = sorted(k for k in example if re.search(r"TOKEN|SECRET|PASSWORD", k))
check(len(secret_keys) >= 5 and all(example[k] == "" or re.fullmatch(r"your_[a-z0-9_]+_here", example[k])
                                    for k in secret_keys),
      f"{', '.join(secret_keys)}: empty or your_..._here")
check(example.get("WEBAPP_SECRET_KEY") == "" and example.get("BOT_API_SECRET") == "",
      "the session key and the bot API secret are empty, so Compose refuses a copied file")
gitignore = {line.strip() for line in text(".gitignore").splitlines()}
check({".env", ".env.*", "!.env.example", "backups/", "logs/", "data/", "*.pem", "*.key"} <= gitignore,
      "git ignores .env, backups, logs, data and key files")
dockerignore = {line.strip() for line in text(".dockerignore").splitlines()}
check({"**/.env", "**/.env.*"} <= dockerignore and any(d.startswith("backups") for d in dockerignore)
      and any(d.startswith("logs") for d in dockerignore),
      "Docker leaves .env, backups and logs out of the images")

# ── Containers ───────────────────────────────────────────────────────
print("containers")
# name:tag@sha256:<64 hex>: the tag for people and Dependabot, the digest decides.
PINNED_IMAGE = re.compile(r"[a-z0-9./_-]+:[\w.-]+@sha256:[0-9a-f]{64}")
bases = {}
for dockerfile, user in (("Dockerfile", "botuser"), ("Dockerfile.webapp", "appuser")):
    lines = [line.strip() for line in text(dockerfile).splitlines() if line.strip() and not line.startswith("#")]
    froms = [line.split()[1] for line in lines if line.upper().startswith("FROM ")]
    bases[dockerfile] = froms
    check(froms and all(PINNED_IMAGE.fullmatch(f) for f in froms),
          f"{dockerfile} builds on an image pinned by digest: {froms}")
    users = [line.split()[1] for line in lines if line.upper().startswith("USER ")]
    check(users and users[-1] == user, f"{dockerfile} runs as {user}, not root")
    check(not any(re.match(r"ADD\s+https?://", line, re.I) for line in lines),
          f"{dockerfile} downloads nothing with ADD (no checksum)")
    secret_env = [line for line in lines if re.match(r"(ENV|ARG)\s+\S*(TOKEN|SECRET|PASSWORD)\S*\s*=?\s*\S", line, re.I)]
    check(not secret_env, f"{dockerfile} bakes no secret into the image" + report(secret_env))
    installs = [line for line in lines if "pip install" in line]
    unpinned = [line for line in installs
                if not re.search(r"-r requirements[\w.]*\.txt", line) and not re.search(r"\S+==\S+", line)]
    check(installs and not unpinned, f"{dockerfile} installs only pinned libraries" + report(unpinned))
    unchecked = [line for line in installs if "--require-hashes" not in line or "--only-binary :all:" not in line]
    check(installs and not unchecked, f"{dockerfile}: pip checks every file's hash and runs no library's setup code"
          + report(unchecked))
check(bases["Dockerfile"] == bases["Dockerfile.webapp"], "both images build on the same base (one Python for both)")
check(re.search(r"useradd --uid 1000\b", text("Dockerfile")), "the bot's user is UID 1000 (the setup scripts chown to it)")
for req in ("requirements.txt", "requirements.webapp.txt"):
    joined = text(req).replace("\\\n", " ")  # a library's hashes follow on continued lines
    entries = [line.split("#")[0].strip() for line in joined.splitlines() if line.split("#")[0].strip()]
    loose = [e.split()[0] for e in entries
             if not re.fullmatch(r"[A-Za-z0-9_.\-]+==[A-Za-z0-9_.+\-]+(\s+--hash=sha256:[0-9a-f]{64})+", e)]
    check(entries and not loose, f"{req}: all {len(entries)} libraries pinned with == and SHA-256 hashes"
          + report(loose))
    pinned = {re.sub(r"[-_.]+", "-", e.split("==")[0]).lower() for e in entries}
    source = req.replace(".txt", ".in")
    direct = {re.sub(r"[-_.]+", "-", re.match(r"[\w.-]+", line)[0]).lower()
              for line in text(source).splitlines() if line.strip() and not line.startswith("#")}
    check(direct and direct <= pinned, f"{req} has every library {source} names ({len(direct)})"
          + report(sorted(direct - pinned)))

compose = text("docker-compose.yml")
body = "\n".join(line for line in compose.splitlines() if not line.lstrip().startswith("#"))
ports, in_ports, indent = [], False, 0
for line in body.splitlines():
    stripped = line.strip()
    if stripped == "ports:":
        in_ports, indent = True, len(line) - len(line.lstrip())
    elif in_ports and stripped.startswith("- ") and len(line) - len(line.lstrip()) > indent:
        ports.append(stripped[2:].strip("\"'"))
    elif stripped:
        in_ports = False
check(ports and all(p.startswith("127.0.0.1:") for p in ports),
      f"every published port is on 127.0.0.1 only (Docker's ports bypass UFW): {ports}")
risky = [w for w in ("privileged:", "network_mode: host", "docker.sock", "cap_add:", "pid: host", "ipc: host")
         if w in body]
check(not risky, "no privileged containers, host networking, Docker socket or added capabilities" + report(risky))
images = re.findall(r"^\s*image:\s*(\S+)", body, re.M)
loose = sorted({i for i in images if not PINNED_IMAGE.fullmatch(i)})
check(len(images) >= 3 and not loose, f"every Compose image is pinned by digest ({len(images)} images)"
      + report(loose))
postgres = {i for i in images if i.startswith("postgres:")}
check(len(postgres) == 1, f"the database and the backup service use the same postgres image: {sorted(postgres)}")
for key in ("DISCORD_TOKEN", "DB_PASSWORD", "BOT_API_SECRET", "WEBAPP_SECRET_KEY", "DISCORD_CLIENT_SECRET"):
    uses = re.findall(r"\$\{" + key + r"(:\?|:-|\})", body)
    check(uses and all(u == ":?" for u in uses), f"Compose won't start without {key} (${{{key}:?...}})")


def service(name):
    """A service's lines in docker-compose.yml (comments removed)."""
    lines = body.splitlines()
    start = lines.index(f"  {name}:")
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].strip() and len(lines[i]) - len(lines[i].lstrip()) <= 2), len(lines))
    return "\n".join(lines[start + 1:end])


for name in ("bot", "webapp"):
    block = service(name)
    check(re.search(r"^    security_opt:\s*\n\s+- \"?no-new-privileges:true\"?\s*$", block, re.M),
          f"{name}: no-new-privileges (nothing in it can gain privileges, e.g. through su)")
    check(re.search(r"^    cap_drop:\s*\n\s+- \"?ALL\"?\s*$", block, re.M) and "cap_add" not in block,
          f"{name}: every Linux capability dropped, none added back")

# ── CI ───────────────────────────────────────────────────────────────
print("the CI workflow")
for wf in sorted((REPO / ".github" / "workflows").glob("*.y*ml")):
    w = wf.read_text(encoding="utf-8")
    name = rel(wf)
    check(re.search(r"^permissions:\s*\n\s+contents:\s*read\s*$", w, re.M) and "write-all" not in w
          and not re.search(r":\s*write\b", w), f"{name}: the job's token can only read")
    check("pull_request_target" not in w, f"{name}: no pull_request_target (it runs fork code with secrets)")
    check(not re.search(r"\$\{\{\s*(github\.event\.|github\.head_ref|inputs\.)", w),
          f"{name}: no text from an event (PR titles, branch names) is pasted into a step")
    actions = re.findall(r"uses:[ \t]*(\S+)(.*)", w)
    loose = [a + c for a, c in actions if not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", a)
             or not re.fullmatch(r"\s+# v\d+(\.\d+)*", c)]
    check(actions and not loose, f"{name}: every action is pinned to a full commit SHA, its version in a"
          " comment (a tag can be moved to other code)" + report(loose))
    tools = re.findall(r"pipx run (\S+)", w)
    check(all("==" in t for t in tools), f"{name}: tools it installs are pinned: {tools}")
    service_images = re.findall(r"^\s+image:\s*(\S+)", w, re.M)
    loose = [i for i in service_images if not PINNED_IMAGE.fullmatch(i)]
    check(not loose, f"{name}: its service containers are pinned by digest ({len(service_images)})" + report(loose))

dependabot = (REPO / ".github" / "dependabot.yml").read_text(encoding="utf-8")
ecosystems = set(re.findall(r"package-ecosystem:\s*\"?([\w-]+)\"?", dependabot))
check({"github-actions", "docker", "docker-compose"} <= ecosystems and dependabot.count("interval:") >= 3,
      f"Dependabot proposes updates to the pinned actions and images: {sorted(ecosystems)}")

# ── Templates ────────────────────────────────────────────────────────
print("templates escape what they show")
unescaped = []
for page in sorted((REPO / "webapp" / "templates").glob("*.html")):
    html = page.read_text(encoding="utf-8")
    if re.search(r"autoescape\s+false", html, re.I):
        unescaped.append(f"{page.name}: autoescape off")
    for m in re.finditer(r"\{\{([^}]*)\|\s*safe\b", html):
        if not (page.name in ("privacy.html", "terms.html") and m.group(1).strip() == "content_html"):
            unescaped.append(f"{page.name}: {m.group(0)}")
check(not unescaped, "only the legal pages' own HTML is unescaped (its settings are escaped: test_legal.py)"
      + report(unescaped))
webapp_src = "\n".join(text(p) for p in TREES if p.startswith("webapp/"))
check("autoescape=False" not in webapp_src and "Markup(" not in webapp_src,
      "the panel never turns escaping off or marks text as safe in Python")

print(f"\nALL PASSED ({ok_count} checks)")
