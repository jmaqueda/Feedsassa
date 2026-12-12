"""deploy/setup.py, the setup for any system (Windows, macOS, Linux), without
Docker or a network:

- the first run's questions write a complete .env: secrets asked hidden and
  never printed, generated keys, the tunnel or this-computer-only panel,
  backups on or off, only readable by you (mode 600, or on Windows no group
  such as Users or Everyone); a bad answer is asked again, no terminal stops
  it before anything is written;
- an existing .env is kept: a missing BOT_API_SECRET is added (in the file's
  own line endings), missing settings stop it with their names;
- .env values, COMPOSE_PROFILES, BACKUP_KEEP_DAYS and the privacy policy's
  backup sentence are read as the Compose file and setup-ubuntu.sh read them;
- `backup` writes a gzipped dump only you can read, removes dumps older
  than BACKUP_KEEP_DAYS whole days, and leaves nothing behind when pg_dump
  fails (a stand-in docker command);
- on Linux, Docker refused to your user is used through sudo, and missing or
  stopped Docker stops it with a hint (stand-in docker and sudo commands);
- the summary has the right steps and no secrets; the Compose file's backup
  service is a profile, writes only to ./backups and publishes no port;
- the script is Python 3.8 grammar and imports only the standard library.

Run: python tests/test_setup_py.py /path/to/Tausendsassa   (any system)
"""
import ast
import builtins
import contextlib
import getpass
import gzip
import importlib.util
import io
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
SCRIPT = REPO / "deploy" / "setup.py"
spec = importlib.util.spec_from_file_location("feedsassa_setup", str(SCRIPT))
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


WORK = Path(tempfile.mkdtemp())


def new_install_dir():
    folder = Path(tempfile.mkdtemp(dir=str(WORK)))
    setup.use_install_dir(folder)
    return folder


def env_of(text):
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#"))


class Terminal:
    """Answers the script's questions; records whether each was hidden."""

    def __init__(self, answers, tty=True):
        self.answers, self.tty, self.asked = list(answers), tty, []

    def _answer(self, prompt, hidden):
        self.asked.append((prompt.strip(), hidden))
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)

    def isatty(self):
        return self.tty


@contextlib.contextmanager
def terminal(answers, tty=True):
    term = Terminal(answers, tty)
    saved = builtins.input, getpass.getpass, sys.stdin
    builtins.input = lambda prompt="": term._answer(prompt, False)
    getpass.getpass = lambda prompt="Password: ", stream=None: term._answer(prompt, True)
    sys.stdin = term
    try:
        yield term
    finally:
        builtins.input, getpass.getpass, sys.stdin = saved


@contextlib.contextmanager
def captured():
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        yield out, err


def outcome(func, *args, **kwargs):
    """(return value or the SetupError, stdout, stderr)"""
    with captured() as (out, err):
        try:
            result = func(*args, **kwargs)
        except setup.SetupError as e:
            result = e
    return result, out.getvalue(), err.getvalue()


def private_to_me(path):
    if os.name != "nt":
        return stat.S_IMODE(path.stat().st_mode) in (0o600, 0o700)
    acl = subprocess.run(["icacls", str(path)], capture_output=True, text=True).stdout
    return not re.search(r"Everyone|\\Users:|Authenticated Users", acl)


TOKEN = "MTU3" + "A" * 22 + ".Gx1yZ2." + "b" * 30
CLIENT_SECRET = "s3cr3t-client-" + "x" * 10
TUNNEL = "eyJ" + "T" * 90
OWNER, CLIENT_ID = "123456789012345678", "234567890123456789"

print("runs on Python 3.8 with the standard library only")
source = SCRIPT.read_text(encoding="utf-8")
tree = ast.parse(source, feature_version=(3, 8))
check(True, "the script parses as Python 3.8")
imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
imported |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
if hasattr(sys, "stdlib_module_names"):
    check(imported <= set(sys.stdlib_module_names), "imports only the standard library: %s" % sorted(imported))
check("__future__" not in imported, "no __future__ import, so Python 3.6/3.7 reach the version check")

print("a new .env, panel through a Cloudflare Tunnel")
folder = new_install_dir()
answers = ["not-a-token", TOKEN, CLIENT_ID, CLIENT_SECRET, OWNER, "panel.example.com", TUNNEL,
           "me@example.com", "Germany"]
with terminal(answers) as term:
    created, out, err = outcome(setup.write_env)
text = setup.ENV_FILE.read_text(encoding="utf-8")
env = env_of(text)
check(created is True and not term.answers, "write_env made the .env from the answers")
check("That doesn't look like a bot token" in err and [h for p, h in term.asked].count(True) == 4,
      "a bad token is asked again; the token, client secret and tunnel token are asked hidden")
check(not any(h for p, h in term.asked if "ID" in p or "hostname" in p or "Contact" in p),
      "IDs, hostname and contact are asked visibly")
check(env["DISCORD_TOKEN"] == TOKEN and env["DISCORD_CLIENT_SECRET"] == CLIENT_SECRET
      and env["CLOUDFLARE_TUNNEL_TOKEN"] == TUNNEL and env["BOT_OWNER_ID"] == OWNER
      and env["DISCORD_CLIENT_ID"] == CLIENT_ID, "the answers are in .env")
check(re.fullmatch(r"[0-9a-f]{48}", env["DB_PASSWORD"]) and re.fullmatch(r"[0-9a-f]{64}", env["WEBAPP_SECRET_KEY"])
      and re.fullmatch(r"[0-9a-f]{64}", env["BOT_API_SECRET"]) and env["WEBAPP_SECRET_KEY"] != env["BOT_API_SECRET"],
      "database password, session key and bot API secret are generated, all different")
port = int(env["WEBAPP_PORT"])
check(env["WEBAPP_BASE_URL"] == env["WEBAPP_URL"] == "https://panel.example.com" and 8081 <= port <= 8099,
      "the panel's address is the hostname, its port %d on this computer" % port)
check(env["COMPOSE_PROFILES"] == "tunnel,backup" and env["BACKUP_KEEP_DAYS"] == "14"
      and "for 14 days" in env["LEGAL_BACKUPS"] and env["LEGAL_CONTACT"] == '"me@example.com"',
      "tunnel and daily backups on, the privacy policy describes the backups")
secrets_written = [TOKEN, CLIENT_SECRET, TUNNEL, env["DB_PASSWORD"], env["WEBAPP_SECRET_KEY"], env["BOT_API_SECRET"]]
check(not any(s in out + err for s in secrets_written), "no secret is printed")
check(private_to_me(setup.ENV_FILE), "only you can read .env")
check(not list(folder.glob(".env.tmp")) and "\r\n" not in text, "no temporary file left, Unix line endings")
result, out, err = outcome(setup.check_existing_env)
check(result is None and setup.ENV_FILE.read_text(encoding="utf-8") == text and "Added" not in out,
      "the next run keeps it as it is")

print("a new .env, panel on this computer only, no backups")
folder = new_install_dir()
with terminal([TOKEN, CLIENT_ID, CLIENT_SECRET, OWNER, "https://bad host", "", 'say "hi"', "me", ""]) as term:
    created, out, err = outcome(setup.write_env, no_backups=True)
env = env_of(setup.ENV_FILE.read_text(encoding="utf-8"))
check(created is True and "no https://" in err and "Leave out quotes" in err,
      "a URL for the hostname and a quote in the contact are asked again")
check(env["WEBAPP_BASE_URL"] == "http://localhost:" + env["WEBAPP_PORT"] and env["WEBAPP_URL"] == ""
      and env["CLOUDFLARE_TUNNEL_TOKEN"] == "" and not any("Tunnel token" in p for p, h in term.asked),
      "Enter at the hostname: the panel is http://localhost:<port>, no tunnel token asked")
check(env["COMPOSE_PROFILES"] == "" and env["LEGAL_BACKUPS"] == '""' and env["LEGAL_LOCATION"] == '""',
      "--no-backups: no backup profile, and the privacy policy claims none")

print("the questions need a terminal")
folder = new_install_dir()
with terminal([], tty=False):
    result, out, err = outcome(setup.write_env)
check(isinstance(result, setup.SetupError) and "interactive terminal" in str(result)
      and not setup.ENV_FILE.exists(), "no terminal: stops before writing anything")
with terminal([TOKEN]):
    result, out, err = outcome(setup.write_env)
check(isinstance(result, setup.SetupError) and "No input" in str(result) and not setup.ENV_FILE.exists(),
      "input ends halfway: stops, no .env")

print("an existing .env")
FULL = ("DISCORD_TOKEN=token\nDB_PASSWORD=dbpass\nBOT_OWNER_ID=1\nDISCORD_CLIENT_ID=2\n"
        "DISCORD_CLIENT_SECRET=clientsecret\nWEBAPP_SECRET_KEY=sessionkey\n"
        "WEBAPP_BASE_URL=https://panel.example\nCOMPOSE_PROFILES=tunnel,backup\nCLOUDFLARE_TUNNEL_TOKEN=tunnel\n"
        "LEGAL_CONTACT=a\nLEGAL_LOCATION=b\nLEGAL_BACKUPS=c\n")


def with_env(text):
    new_install_dir()
    setup.ENV_FILE.write_bytes(text.encode())
    return setup.ENV_FILE


with_env(FULL)
result, out, err = outcome(setup.check_existing_env)
after = setup.ENV_FILE.read_text(encoding="utf-8")
found = re.findall(r"^BOT_API_SECRET=([0-9a-f]{64})$", after, re.M)
check(result is None and len(found) == 1 and after == FULL + "\n# Shared secret the web panel sends to the bot API "
      "(generated)\nBOT_API_SECRET=" + found[0] + "\n", "a missing BOT_API_SECRET is appended, nothing else changes")
check(found[0] not in out + err and "Added a generated BOT_API_SECRET" in out, "said, but its value isn't printed")
with_env(FULL.replace("\n", "\r\n").rstrip("\r\n"))
outcome(setup.add_bot_api_secret)
after = setup.ENV_FILE.read_bytes().decode()
check(re.search(r"\r\nLEGAL_BACKUPS=c\r\n\r\n# Shared[^\n]*\r\nBOT_API_SECRET=[0-9a-f]{64}\r\n$", after),
      "a Windows-edited .env (CRLF, no final newline) gets the line in CRLF, on its own line")
with_env(FULL.replace("DISCORD_CLIENT_SECRET=clientsecret\n", "").replace("CLOUDFLARE_TUNNEL_TOKEN=tunnel", "X=1"))
result, _, _ = outcome(setup.check_existing_env)
check(isinstance(result, setup.SetupError) and "DISCORD_CLIENT_SECRET" in str(result)
      and "CLOUDFLARE_TUNNEL_TOKEN" in str(result), "missing settings stop it, named")
with_env(FULL.replace("COMPOSE_PROFILES=tunnel,backup", "COMPOSE_PROFILES=").replace("LEGAL_CONTACT=a", "LEGAL_CONTACT=' '"))
result, out, _ = outcome(setup.check_existing_env)
check(result is None and "No Cloudflare Tunnel" in out and "backups are off" in out
      and "Set LEGAL_CONTACT in .env" in out, "no tunnel, no backups, a blank contact: hints, not errors")
with_env(FULL.replace("WEBAPP_BASE_URL=https://panel.example\n", "").replace("COMPOSE_PROFILES=tunnel,backup", "X=1"))
result, _, _ = outcome(setup.check_existing_env)
check(result is None and "http://localhost:8081/auth/callback" in outcome(setup.print_summary, 14)[1],
      "no WEBAPP_BASE_URL: Compose's default, http://localhost:8081, as for a manual install")

print("reading .env like Compose")
with_env("﻿A='single quoted'\r\nB=\"double\"\r\nC=\r\nD=plain value\r\nD=second\r\n")
check(setup.env_value("A") == "single quoted" and setup.env_value("B") == "double", "quotes are removed")
check(setup.env_value("C", "dflt") == "dflt" and setup.env_value("Z", "z") == "z", "empty or missing: the default")
check(setup.env_value("D") == "plain value", "CRLF and a BOM (Notepad) don't stick to values; the first line counts")
with_env("COMPOSE_PROFILES= tunnel , backup\n")
check(setup.tunnel_enabled() and setup.backups_enabled(), "COMPOSE_PROFILES with spaces")
with_env("COMPOSE_PROFILES=tunnels,backups\n")
check(not setup.tunnel_enabled() and not setup.backups_enabled(), "only whole profile names count")
for value, good in (("7", True), ("9999", True), ("0", False), ("07", False), ("ten", False), ("10000", False)):
    with_env("BACKUP_KEEP_DAYS=%s\n" % value)
    result, _, _ = outcome(setup.backup_keep_days)
    check((result == int(value)) if good else isinstance(result, setup.SetupError),
          "BACKUP_KEEP_DAYS=%s is %s" % (value, "taken" if good else "refused"))
with_env("COMPOSE_PROFILES=backup\nLEGAL_BACKUPS='kept for 14 days'\n")
_, _, err = outcome(setup.check_legal_backups, 7)
check("says 14 days, but backups are kept 7 days" in err, "the privacy policy's days differ: warned")
_, _, err = outcome(setup.check_legal_backups, 14)
check(err == "", "the same days: nothing said")
with_env("COMPOSE_PROFILES=tunnel\nLEGAL_BACKUPS='made every day'\n")
_, _, err = outcome(setup.check_legal_backups, 14)
check("still describes daily backups" in err, "backups off but the policy promises them: warned")

print("the panel's port")
listener, busy = None, None
for candidate in range(8081, 8099):
    try:
        listener = socket.socket()
        listener.bind(("127.0.0.1", candidate))
        listener.listen(1)
        busy = candidate
        break
    except OSError:
        listener.close()
if busy:
    check(setup.port_in_use(busy) and setup.pick_port(busy) > busy, "a port something listens on is skipped (%d)" % busy)
    listener.close()
else:
    print("  SKIPPED - no free port in 8081-8098 to test with")

print("backup: a dump only you can read, old ones removed")
folder = new_install_dir()
setup.ENV_FILE.write_text("BACKUP_KEEP_DAYS=14\n")
fake_docker = WORK / "fake_docker.py"
fake_docker.write_text(
    "import os, sys\n"
    "if os.environ.get('FAIL_DUMP'):\n"
    "    sys.stderr.write('pg_dump: error: connection to server failed\\n'); sys.exit(1)\n"
    "assert sys.argv[1:] == ['exec', 'tausendsassa-db', 'pg_dump', '-U', 'tausendsassa', '-d', 'tausendsassa', "
    "'--no-owner'], sys.argv\n"
    "sys.stdout.buffer.write(b'-- dump\\nCREATE TABLE feeds (id int);\\n' * 1000)\n")
saved_docker = setup.DOCKER
setup.DOCKER = [sys.executable, str(fake_docker)]
setup.BACKUP_DIR.mkdir()
day = 86400
for name, age in (("feedsassa-old.sql.gz", 15 * day + 60), ("feedsassa-edge.sql.gz", 14.5 * day),
                  ("notes.txt", 40 * day)):
    (setup.BACKUP_DIR / name).write_text("x")
    os.utime(str(setup.BACKUP_DIR / name), (time.time() - age, time.time() - age))
try:
    saved = setup.run_backup()
finally:
    setup.DOCKER = saved_docker
dumps = sorted(p.name for p in setup.BACKUP_DIR.glob("feedsassa-2*.sql.gz"))
check(len(dumps) == 1 and re.fullmatch(r"feedsassa-\d{8}-\d{6}\.sql\.gz", dumps[0]) and dumps[0] in saved,
      "one dump, named by its UTC time: %s" % saved)
content = gzip.decompress((setup.BACKUP_DIR / dumps[0]).read_bytes())
check(content == b"-- dump\nCREATE TABLE feeds (id int);\n" * 1000, "it holds pg_dump's output, gzipped")
check(private_to_me(setup.BACKUP_DIR) and private_to_me(setup.BACKUP_DIR / dumps[0]),
      "only you can read backups/ and the dump")
left = {p.name for p in setup.BACKUP_DIR.iterdir()}
check("feedsassa-old.sql.gz" not in left and "feedsassa-edge.sql.gz" in left and "notes.txt" in left,
      "a dump 15 days old is removed; one 14.5 days old and other files stay (like find -mtime +14)")
os.environ["FAIL_DUMP"] = "1"
setup.DOCKER = [sys.executable, str(fake_docker)]
try:
    setup.run_backup()
    failed = None
except setup.BackupFailed as e:
    failed = str(e)
finally:
    setup.DOCKER = saved_docker
    del os.environ["FAIL_DUMP"]
check(failed == "pg_dump: error: connection to server failed", "a failed pg_dump says why: %s" % failed)
check({p.name for p in setup.BACKUP_DIR.iterdir()} == left, "and leaves no file behind")

print("finding Docker (Linux)")
if sys.platform.startswith("linux") and os.geteuid() != 0:
    bin_dir = WORK / "bin"
    bin_dir.mkdir()

    def fake(name, body):
        (bin_dir / name).write_text("#!/bin/sh\n" + body)
        (bin_dir / name).chmod(0o755)

    fake("sudo", 'AS_ROOT=1 exec "$@"\n')
    fake("docker", 'case "$1" in\n'
                   '  info) [ -n "$DOWN" ] && { echo "Cannot connect to the Docker daemon at unix:///var/run/docker.sock" >&2; exit 1; }\n'
                   '        [ -z "$AS_ROOT" ] && { echo "permission denied while trying to connect to the docker API" >&2; exit 1; }\n'
                   '        echo "29.1.0|${ARCH:-x86_64}|536870912" ;;\n'
                   '  compose) echo 5.0.0 ;;\n'
                   'esac\n')
    saved_path = os.environ["PATH"]
    os.environ["PATH"] = "%s:%s" % (bin_dir, saved_path)
    try:
        setup.DOCKER = ["docker"]
        result, out, err = outcome(setup.find_docker)
        check(result is None and setup.DOCKER == ["sudo", "docker"] and "uses sudo" in out,
              "Docker refused to your user: it's used through sudo")
        check("Docker 29.1.0 with Compose 5.0.0" in out and "only 512 MB of memory" in err,
              "says the versions, warns about little memory")
        check(re.search(r"Status:\s+sudo docker compose ps", outcome(setup.print_summary, 14)[1]),
              "the summary's commands include sudo")
        setup.DOCKER = ["docker"]
        os.environ["ARCH"] = "riscv64"
        result, _, _ = outcome(setup.find_docker)
        check(isinstance(result, setup.SetupError) and "x86-64 or ARM64" in str(result), "other CPUs are refused")
        del os.environ["ARCH"]
        setup.DOCKER = ["docker"]
        os.environ["DOWN"] = "1"
        result, _, _ = outcome(setup.find_docker)
        check(isinstance(result, setup.SetupError) and "systemctl start docker" in str(result),
              "Docker stopped: says how to start it")
        del os.environ["DOWN"]
        os.environ["PATH"] = str(WORK / "nothing")
        setup.DOCKER = ["docker"]
        result, _, _ = outcome(setup.find_docker)
        check(isinstance(result, setup.SetupError) and "docs.docker.com/engine/install" in str(result),
              "no Docker: says where to get it")
    finally:
        os.environ["PATH"] = saved_path
        setup.DOCKER = ["docker"]
else:
    print("  SKIPPED - stand-in commands need Linux and a user other than root")

print("the summary")
with_env(FULL.replace("WEBAPP_BASE_URL=https://panel.example", "WEBAPP_BASE_URL=https://panel.example.com")
         + "BOT_API_SECRET=" + "ab" * 32 + "\nWEBAPP_PORT=8082\n")
_, out, _ = outcome(setup.print_summary, 14)
check("hostname  panel.example.com" in out and "https://panel.example.com/auth/callback" in out
      and "client_id=2&permissions=536923136&scope=bot%20applications.commands" in out,
      "tunnel: the public hostname, the OAuth redirect and the invite link")
check(re.search(r"Backup now:\s+\S+ \S+setup\.py backup", out) and "14 days kept" in out, "backups and how to make one")
check(not any(s in out for s in ("clientsecret", "sessionkey", "dbpass", "ab" * 32)), "no secret in it")
with_env(FULL.replace("WEBAPP_BASE_URL=https://panel.example", "WEBAPP_BASE_URL=http://localhost:8082")
         .replace("COMPOSE_PROFILES=tunnel,backup", "COMPOSE_PROFILES=") + "WEBAPP_PORT=8082\n")
_, out, _ = outcome(setup.print_summary, 14)
check("Public Hostname" not in out and "Publish the panel" not in out and "http://localhost:8082/auth/callback" in out
      and re.search(r"Backups:\s+off", out), "this computer only: no tunnel step, the localhost redirect, backups off")

print("the Compose file's backup service")
try:
    import yaml
except ImportError:
    yaml = None
if yaml:
    services = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    backup = services["backup"]
    check(backup.get("profiles") == ["backup"] and backup["container_name"] == setup.BACKUP_CONTAINER,
          "only with COMPOSE_PROFILES=backup, named as setup.py expects")
    check(backup["image"] == services["postgres"]["image"], "pg_dump from the database's own image")
    check(backup["volumes"] == ["./backups:/backups"] and "ports" not in backup and "expose" not in backup,
          "writes only to ./backups and publishes no port")
    script = backup["command"][0]
    check("-mmin -1440" in script and "-mtime +\"$$KEEP_DAYS\"" in script and "umask 077" in script,
          "a dump when the newest is a day old, old ones removed, only root can read them")
    check(".env" not in script and "backups/" in (REPO / ".gitignore").read_text() and
          "backups/" in (REPO / ".dockerignore").read_text(), "backups/ is kept out of git and the images")
else:
    print("  SKIPPED - needs PyYAML (the bot image has it)")

shutil.rmtree(str(WORK), ignore_errors=True)
print("\nALL PASSED (%d checks)" % ok_count)
