#!/usr/bin/env python3
"""Feedsassa: install or update on any computer with Docker: Windows, macOS
or Linux, x86-64 or ARM64. See DEPLOY.md, section 7.

    git clone https://github.com/jmaqueda/Feedsassa.git feedsassa
    python3 feedsassa/deploy/setup.py        (Windows: py feedsassa\\deploy\\setup.py)

It works on the clone it lives in. Run it again at any time to update: it
pulls the latest code, backs up the database, rebuilds, restarts and removes
the old images. Your .env (secrets) is created once and never overwritten;
an update only adds a generated BOT_API_SECRET to an .env that lacks one.

    python3 deploy/setup.py backup           one database backup now, into backups/

Options:
    --branch BRANCH   branch to deploy (default main, or $BRANCH)
    --no-backups      first run only: no daily database backups

Needs Python 3.8+, git, and Docker with Compose v2 (Docker Desktop on Windows
and macOS); it says how to get Docker but doesn't install it. The first run
asks questions, so run it in an interactive terminal. Daily backups come from
the Compose file's `backup` service (COMPOSE_PROFILES=backup). On an Ubuntu
server, deploy/setup-ubuntu.sh also installs Docker and backs up through
cron instead; use one script or the other for an install, not both.

Standard library only, and no syntax newer than Python 3.8, so it runs with
the python3 that macOS and most Linux systems already have.
"""
import argparse
import getpass
import gzip
import http.client
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

BOT_UID = 1000                  # botuser in the bot image (pinned in Dockerfile)
DB_CONTAINER = "tausendsassa-db"
DB_VOLUME = "tausendsassa-postgres-data"
BOT_CONTAINER = "tausendsassa-bot"
TUNNEL_CONTAINER = "tausendsassa-tunnel"
BACKUP_CONTAINER = "tausendsassa-backup"
BACKUP_PATTERN = "feedsassa-*.sql.gz"
DEFAULT_KEEP_DAYS = 14
FIRST_PORT, LAST_PORT = 8081, 8099
DEFAULT_BASE_URL = "http://localhost:8081"   # the Compose file's default
INVITE_PERMISSIONS = 536923136
SCRIPT = "deploy/setup.py"

IS_WINDOWS = os.name == "nt"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

# The answers' formats (the same checks as deploy/setup-ubuntu.sh).
TOKEN_RE = r"[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{20,}"
ID_RE = r"[0-9]{17,20}"
CLIENT_SECRET_RE = r"[A-Za-z0-9_-]{16,}"
HOSTNAME_RE = r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}"
TUNNEL_TOKEN_RE = r"[A-Za-z0-9+/=_-]{80,}"
# These answers go into double quotes in .env, so they can't hold these.
TEXT_RE = r'[^"$`\\]{0,200}'
TEXT_ERROR = 'Leave out quotes ("), $, ` and \\.'

INSTALL_DIR = ENV_FILE = BACKUP_DIR = Path()


def use_install_dir(path):
    """Work on the clone at `path` (tests point this at a temporary folder)."""
    global INSTALL_DIR, ENV_FILE, BACKUP_DIR
    INSTALL_DIR = Path(path).resolve()
    ENV_FILE = INSTALL_DIR / ".env"
    BACKUP_DIR = INSTALL_DIR / "backups"


use_install_dir(Path(__file__).resolve().parent.parent)

# ["sudo", "docker"] on Linux when only root may use Docker (find_docker).
DOCKER = ["docker"]


# ── Output ──────────────────────────────────────────────────────────────────
# ASCII only: a Windows console or a redirected output may not take more.

COLOR = False


class SetupError(Exception):
    """Stops the setup with a message (main prints it as an ERROR)."""


class BackupFailed(Exception):
    pass


def paint(code, text):
    return "\033[%sm%s\033[0m" % (code, text) if COLOR else text


def log(message):
    print("\n" + paint("1;34", "==>") + " " + message, flush=True)


def info(message):
    print("    " + message, flush=True)


def warn(message):
    print(paint("1;33", "WARNING:") + " " + message, file=sys.stderr, flush=True)


def die(message):
    raise SetupError(message)


def enable_colors():
    global COLOR
    # Windows' classic console shows escape codes as text; Windows Terminal
    # (WT_SESSION) and Git Bash (TERM) understand them.
    COLOR = sys.stdout.isatty() and (not IS_WINDOWS or "WT_SESSION" in os.environ or "TERM" in os.environ)


def last_line(text):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


# ── Running commands ────────────────────────────────────────────────────────

def run(cmd, capture=True, input_text=None, cwd=None, env=None):
    """Run a command; never raises for its exit code. Output is decoded as
    UTF-8 whatever the system's code page (container logs hold emoji)."""
    try:
        return subprocess.run(
            cmd, cwd=cwd, env=env, input=input_text,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            encoding="utf-8", errors="replace")
    except OSError as e:  # the program is missing or can't start
        return subprocess.CompletedProcess(cmd, 127, "", str(e))


def docker(*args, **kwargs):
    return run(DOCKER + list(args), **kwargs)


def compose(*args):
    """`docker compose` in the clone, its output shown as it runs."""
    return run(DOCKER + ["compose"] + list(args), capture=False, cwd=str(INSTALL_DIR))


def git(*args):
    return run(["git", "-C", str(INSTALL_DIR)] + list(args))


def docker_cmd():
    return " ".join(DOCKER)


def python_cmd():
    if IS_WINDOWS:
        return "py" if shutil.which("py") else "python"
    return "python3"


def setup_cmd():
    return "%s %s" % (python_cmd(), INSTALL_DIR / SCRIPT)


# ── Checks ──────────────────────────────────────────────────────────────────

def docker_hint():
    if IS_WINDOWS:
        return ("Install Docker Desktop (https://docs.docker.com/desktop/setup/install/windows-install/, "
                "or: winget install Docker.DockerDesktop), start it, then run this again.")
    if IS_MAC:
        return ("Install Docker Desktop (https://docs.docker.com/desktop/setup/install/mac-install/, "
                "or: brew install --cask docker), start it, then run this again.")
    return ("Install Docker Engine with the Compose plugin (https://docs.docker.com/engine/install/), "
            "then run this again. On Ubuntu, deploy/setup-ubuntu.sh installs it for you.")


def check_clone():
    if sys.version_info < (3, 8):
        die("This needs Python 3.8 or newer (this is %d.%d)." % sys.version_info[:2])
    if not ((INSTALL_DIR / "docker-compose.yml").is_file() and (INSTALL_DIR / ".git").exists()):
        die("Run this script from a clone of the repository (git clone, see DEPLOY.md), not a download.")
    if not shutil.which("git"):
        die("git is missing; install it, then run this again.")


def find_docker():
    """Docker and Compose v2 are installed and the daemon answers. On Linux,
    uses sudo when only root may talk to Docker."""
    global DOCKER
    if not shutil.which("docker"):
        die("Docker isn't installed (there's no 'docker' command). " + docker_hint())
    query = ["info", "--format", "{{.ServerVersion}}|{{.Architecture}}|{{.MemTotal}}"]
    probe = docker(*query)
    if (probe.returncode != 0 and IS_LINUX and os.geteuid() != 0 and shutil.which("sudo")
            and "permission denied" in probe.stderr.lower()):
        info("Your user can't use Docker directly, so this uses sudo (it may ask for your password).")
        info("To use Docker without sudo, see https://docs.docker.com/engine/install/linux-postinstall/")
        DOCKER = ["sudo", "docker"]
        probe = docker(*query)
    if probe.returncode != 0:
        detail = last_line(probe.stderr) or "no answer"
        if IS_WINDOWS or IS_MAC:
            die("Docker isn't running (%s). Start Docker Desktop, wait until it says it's running, "
                "then run this again." % detail)
        die("Can't reach Docker (%s). Start it (sudo systemctl start docker), then run this again." % detail)
    version, arch, memory = (probe.stdout.strip().split("|") + ["", ""])[:3]
    if arch and arch.lower() not in ("x86_64", "amd64", "aarch64", "arm64"):
        die("Docker runs on %s here; Feedsassa's images need x86-64 or ARM64." % arch)
    versions = docker("compose", "version", "--short")
    if versions.returncode != 0:
        die("Docker Compose v2 ('docker compose') is missing. " + docker_hint())
    info("Docker %s with Compose %s." % (version, versions.stdout.strip()))
    if memory.isdigit() and int(memory) < 2 ** 30:
        where = " (Docker Desktop: Settings > Resources)" if not IS_LINUX else ""
        warn("Docker has only %d MB of memory%s. Feedsassa needs about 600-800 MB."
             % (int(memory) // 2 ** 20, where))
    check_disk()


def check_disk():
    path = Path("/var/lib/docker") if IS_LINUX and Path("/var/lib/docker").is_dir() else INSTALL_DIR
    try:
        free_gb = shutil.disk_usage(str(path)).free // 2 ** 30
    except OSError:
        return
    if free_gb < 5:
        warn("Only %d GB free for Docker (%s). The images need about 2 GB, plus room for logs and backups."
             % (free_gb, path))


def ensure_docker_at_boot():
    """On Linux with systemd, Docker starts at boot, so the containers come back
    after a reboot (an existing install may be socket-activated or disabled).
    Docker Desktop's own setting covers Windows and macOS (print_summary)."""
    if not IS_LINUX or not shutil.which("systemctl"):
        return
    unit = run(["systemctl", "list-unit-files", "--no-legend", "docker.service"])
    if unit.returncode != 0 or not unit.stdout.strip():
        return
    if run(["systemctl", "is-enabled", "docker.service"]).stdout.strip() == "enabled":
        return
    cmd = ["systemctl", "enable", "--now", "docker.service"]
    if os.geteuid() != 0:
        cmd = ["sudo"] + cmd
    if run(cmd).returncode == 0:
        info("Docker now starts at boot, so the bot comes back after a reboot.")
    else:
        warn("Couldn't make Docker start at boot (sudo systemctl enable docker). After a reboot, start it yourself.")


# ── Code ────────────────────────────────────────────────────────────────────

def update_code(branch):
    log("Updating the code in %s (%s)" % (INSTALL_DIR, branch))
    for args, problem in (
            (("fetch", "--quiet", "origin", branch), "Couldn't fetch origin/%s" % branch),
            (("checkout", "--quiet", branch), "Couldn't switch to %s" % branch)):
        result = git(*args)
        if result.returncode != 0:
            die("%s: %s" % (problem, last_line(result.stderr)))
    if git("merge", "--ff-only", "--quiet", "origin/" + branch).returncode != 0:
        die("Local changes in %s conflict with origin/%s. Resolve them, then run this again."
            % (INSTALL_DIR, branch))
    info("At commit " + git("log", "-1", "--format=%h %s").stdout.strip())


def script_version():
    """The committed version (git blob) of this script."""
    return git("rev-parse", "HEAD:" + SCRIPT).stdout.strip()


def rerun_if_updated(before, argv):
    """Python already read this run's code, so after the pull brought a new
    version of this script, run that one; its new steps apply right away."""
    if not before or script_version() == before or os.environ.get("FEEDSASSA_SETUP_RERUN"):
        return
    info("This script was updated; running the new version.")
    env = dict(os.environ, FEEDSASSA_SETUP_RERUN="1")
    raise SystemExit(subprocess.call([sys.executable, str(INSTALL_DIR / SCRIPT)] + list(argv), env=env))


# ── Configuration (.env) ────────────────────────────────────────────────────

def env_value(key, default=""):
    """KEY's value in .env without surrounding quotes, else the default.
    Read, never executed."""
    try:
        text = ENV_FILE.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return default
    for line in text.splitlines():
        if line.startswith(key + "="):
            value = line[len(key) + 1:]
            quoted = re.fullmatch(r'"(.*)"|\'(.*)\'', value)
            if quoted:
                value = quoted.group(1) if quoted.group(1) is not None else quoted.group(2)
            return value or default
    return default


def profiles():
    return {p.strip() for p in env_value("COMPOSE_PROFILES").split(",") if p.strip()}


def tunnel_enabled():
    return "tunnel" in profiles()


def backups_enabled():
    return "backup" in profiles()


def env_filled(key):
    """Set to something other than blanks or empty quotes."""
    return bool(re.sub(r"[\"' ]", "", env_value(key)))


def backup_keep_days():
    days = env_value("BACKUP_KEEP_DAYS", str(DEFAULT_KEEP_DAYS))
    if not re.fullmatch(r"[1-9][0-9]{0,3}", days):
        die("BACKUP_KEEP_DAYS in .env must be a number of days (1-9999), not '%s'." % days)
    return int(days)


def check_legal_backups(keep_days):
    """Warn when the privacy policy's backup sentence no longer matches the backups."""
    text = env_value("LEGAL_BACKUPS")
    if not text.strip():
        return
    if not backups_enabled():
        if re.search(r"every (day|night)", text):
            warn("LEGAL_BACKUPS in .env (shown in the privacy policy) still describes daily backups, but "
                 "they're off (COMPOSE_PROFILES has no 'backup'). Update it, then run this again.")
        return
    days = re.search(r"([0-9]+) days", text)
    if days and int(days.group(1)) != keep_days:
        warn("LEGAL_BACKUPS in .env (shown in the privacy policy) says %s days, but backups are kept %d days "
             "(BACKUP_KEEP_DAYS). Update it, then run this again." % (days.group(1), keep_days))


def make_private(path, directory=False):
    """Only you can read it: mode 600 (700 for a folder), or on Windows only
    your account, SYSTEM and Administrators, as in your user folder."""
    if not IS_WINDOWS:
        try:
            path.chmod(0o700 if directory else 0o600)
        except OSError as e:
            warn("Couldn't limit who can read %s: %s" % (path, e))
        return
    user = run(["whoami"]).stdout.strip()
    grant = "(OI)(CI)F" if directory else "F"
    result = run(["icacls", str(path), "/inheritance:r", "/grant:r", "%s:%s" % (user, grant),
                  "*S-1-5-18:" + grant, "*S-1-5-32-544:" + grant]) if user else None
    if result is None or result.returncode != 0:
        warn("Couldn't limit who can read %s (icacls): %s"
             % (path, last_line(result.stdout or result.stderr) if result else "unknown user"))


def write_private(path, content):
    """Write a new file only you can read (via a temporary file, so a failure
    can't leave half an .env behind)."""
    tmp = path.with_name(path.name + ".tmp")
    if tmp.exists():
        tmp.unlink()
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    make_private(tmp)
    os.replace(str(tmp), str(path))


def add_bot_api_secret():
    """An .env from before BOT_API_SECRET existed gets a generated one."""
    # Bytes, not read_text(), which would turn the file's \r\n into \n.
    text = ENV_FILE.read_bytes().decode("utf-8-sig", "replace")
    if re.search(r"^BOT_API_SECRET=", text, re.M):
        return
    nl = "\r\n" if "\r\n" in text else "\n"  # a Windows-edited .env keeps its line endings
    addition = ("" if not text or text.endswith("\n") else nl)  # the last line may lack its newline
    addition += nl + "# Shared secret the web panel sends to the bot API (generated)" + nl
    addition += "BOT_API_SECRET=" + secrets.token_hex(32) + nl
    try:
        with open(str(ENV_FILE), "a", encoding="utf-8", newline="") as f:
            f.write(addition)
    except OSError as e:
        die("Couldn't add BOT_API_SECRET to %s (%s). Add a line BOT_API_SECRET=<64 random hex characters> "
            "yourself, then run this again." % (ENV_FILE, e))
    info("Added a generated BOT_API_SECRET to .env (the web panel's key to the bot API).")


def check_existing_env(no_backups=False):
    info("Keeping the existing .env.")
    add_bot_api_secret()
    missing = [key for key in ("DISCORD_TOKEN", "DB_PASSWORD", "BOT_OWNER_ID", "DISCORD_CLIENT_ID",
                               "DISCORD_CLIENT_SECRET", "WEBAPP_SECRET_KEY", "BOT_API_SECRET")
               if not env_value(key)]
    if tunnel_enabled() and not env_value("CLOUDFLARE_TUNNEL_TOKEN"):
        missing.append("CLOUDFLARE_TUNNEL_TOKEN")
    if missing:
        die(".env is missing: %s. Add them (see .env.example), then run this again." % " ".join(missing))
    if not tunnel_enabled():
        info("No Cloudflare Tunnel (COMPOSE_PROFILES has no 'tunnel'): the panel listens on 127.0.0.1:%s, "
             "so only this computer reaches it unless you publish it yourself." % env_value("WEBAPP_PORT", "8081"))
    if not backups_enabled():
        info("Daily database backups are off. To turn them on, add backup to COMPOSE_PROFILES in .env")
        info("(for example COMPOSE_PROFILES=backup, or tunnel,backup), then run this again.")
    elif no_backups:
        info("--no-backups only applies to a new .env; to stop backups, take backup out of COMPOSE_PROFILES.")
    legal = [key for key in ("LEGAL_CONTACT", "LEGAL_LOCATION", "LEGAL_BACKUPS") if not env_filled(key)]
    if legal:
        info("The privacy policy and terms still show placeholders. Set %s in .env" % " ".join(legal))
        info("(examples in .env.example), then run this again.")


def ask(prompt, pattern, error, hidden=False):
    """Ask until the answer matches `pattern`; hidden input for secrets."""
    while True:
        try:
            if hidden:
                answer = getpass.getpass("    %s (hidden): " % prompt)
            else:
                answer = input("    %s: " % prompt)
        except EOFError:
            die("No input. Run this in an interactive terminal.")
        answer = answer.strip()
        if re.fullmatch(pattern, answer):
            return answer
        print("    " + error, file=sys.stderr, flush=True)


def port_in_use(port):
    """Something answers on 127.0.0.1:port, or holds it (a busy server may
    refuse a connection while it listens, so binding is tried too)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        if s.connect_ex(("127.0.0.1", port)) == 0:
            return True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if IS_WINDOWS:  # otherwise Windows lets 127.0.0.1 share a port with 0.0.0.0
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        elif IS_LINUX:  # closed connections (TIME_WAIT) don't hold the port
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


def pick_port(start=FIRST_PORT):
    for port in range(start, LAST_PORT + 1):
        if not port_in_use(port):
            return port
    die("No free port between %d and %d for the web panel." % (start, LAST_PORT))


ENV_TEMPLATE = """\
# Feedsassa configuration, written by deploy/setup.py on {today}.
# Secrets: keep this file private and never commit it.

# Discord bot
DISCORD_TOKEN={token}
BOT_OWNER_ID={owner_id}
LOG_LEVEL=INFO

# Database (generated)
DB_PASSWORD={db_password}

# Web panel
DISCORD_CLIENT_ID={client_id}
DISCORD_CLIENT_SECRET={client_secret}
WEBAPP_SECRET_KEY={session_key}
# Shared secret the web panel sends to the bot API (generated)
BOT_API_SECRET={api_secret}
WEBAPP_BASE_URL={base_url}
WEBAPP_URL={public_url}
WEBAPP_PORT={port}

# Optional services: tunnel (cloudflared publishes the panel through a
# Cloudflare Tunnel) and backup (a daily database dump into backups/)
COMPOSE_PROFILES={profiles}
CLOUDFLARE_TUNNEL_TOKEN={tunnel_token}

# The web panel's privacy policy and terms (/privacy, /terms); empty shows a
# placeholder. If you change BACKUP_KEEP_DAYS, update LEGAL_BACKUPS too.
LEGAL_CONTACT="{legal_contact}"
LEGAL_LOCATION="{legal_location}"
LEGAL_BACKUPS="{legal_backups}"

# Database backups: days of dumps to keep in backups/ (run this script again
# after changing it)
BACKUP_KEEP_DAYS={keep_days}
"""


def write_env(no_backups=False):
    """Returns True when it created .env, False when it kept an existing one."""
    if ENV_FILE.exists():
        check_existing_env(no_backups)
        return False
    if not sys.stdin.isatty():
        where = ("PowerShell, Command Prompt or Windows Terminal; Git Bash's window can't hide what you type"
                 if IS_WINDOWS else "over SSH, use ssh -t")
        die("The first run asks questions, so run it in an interactive terminal (%s)." % where)

    log("Configuration: answers go into %s (only readable by you)" % ENV_FILE)
    info("Use a Discord application only this install uses: one bot token must never run in two places.")
    info("Developer Portal: https://discord.com/developers/applications")
    token = ask("Bot token (Bot page)", TOKEN_RE,
                "That doesn't look like a bot token (three parts separated by dots).", hidden=True)
    client_id = ask("Application ID (General Information page)", ID_RE, "Expected a 17-20 digit ID.")
    client_secret = ask("OAuth2 client secret (OAuth2 page, Reset Secret)", CLIENT_SECRET_RE,
                        "That doesn't look like a client secret.", hidden=True)
    owner_id = ask("Your Discord user ID (bot owner)", ID_RE, "Expected a 17-20 digit ID.")
    info("The web panel can be published through a Cloudflare Tunnel (DEPLOY.md, section 1),")
    info("or used on this computer only: then press Enter.")
    hostname = ask("Web panel hostname, e.g. panel.example.com", "(?:%s)?" % HOSTNAME_RE,
                   "Expected a hostname like panel.example.com (no https://), or nothing.")
    tunnel_token = ""
    if hostname:
        info("Cloudflare Zero Trust > Networks > Tunnels > your tunnel: copy the token (the long value after --token).")
        tunnel_token = ask("Cloudflare Tunnel token", TUNNEL_TOKEN_RE,
                           "That doesn't look like a tunnel token.", hidden=True)
    info("The web panel's privacy policy and terms show your details. Press Enter to skip one;")
    info("it shows a placeholder until you add it to .env.")
    legal_contact = ask("Contact for privacy questions (Discord username, email or a URL)", TEXT_RE, TEXT_ERROR)
    legal_location = ask("Country or region of this computer, e.g. Germany or the United States",
                         TEXT_RE, TEXT_ERROR)
    port = pick_port()

    legal_backups = "" if no_backups else (
        "A copy of the database is made every day and before each update, and kept on the same "
        "computer for %d days, readable only by the operator." % DEFAULT_KEEP_DAYS)
    write_private(ENV_FILE, ENV_TEMPLATE.format(
        today=date.today().isoformat(), token=token, owner_id=owner_id,
        db_password=secrets.token_hex(24), client_id=client_id, client_secret=client_secret,
        session_key=secrets.token_hex(32), api_secret=secrets.token_hex(32),
        base_url="https://" + hostname if hostname else "http://localhost:%d" % port,
        public_url="https://" + hostname if hostname else "", port=port,
        profiles=",".join(name for name, on in (("tunnel", hostname), ("backup", not no_backups)) if on),
        tunnel_token=tunnel_token, legal_contact=legal_contact, legal_location=legal_location,
        legal_backups=legal_backups, keep_days=DEFAULT_KEEP_DAYS))
    info("Wrote .env (database password, session key and bot API secret generated).")
    if port != FIRST_PORT:
        info("Port %d is taken on this computer; the panel listens on 127.0.0.1:%d instead." % (FIRST_PORT, port))
    return True


def sync_db_password(new_env):
    """A new .env brings a new DB_PASSWORD, but an existing database volume
    keeps the password it was created with (Postgres ignores POSTGRES_PASSWORD
    then). Set the volume's password to the new one so the data stays usable.
    The SQL goes through stdin, so the password isn't on a command line."""
    if not new_env or docker("volume", "inspect", DB_VOLUME).returncode != 0:
        return
    log("Found the database from an earlier install; setting its password to the new one in .env")
    if compose("up", "-d", "postgres").returncode != 0:
        die("Couldn't start the database; see Docker Compose's message above.")
    user, db = env_value("DB_USER", "tausendsassa"), env_value("DB_NAME", "tausendsassa")
    for _ in range(30):
        if docker("exec", DB_CONTAINER, "pg_isready", "-U", user, "-d", db).returncode == 0:
            break
        time.sleep(2)
    sql = "ALTER USER \"%s\" PASSWORD '%s';\n" % (user, env_value("DB_PASSWORD"))
    if docker("exec", "-i", DB_CONTAINER, "psql", "-q", "-v", "ON_ERROR_STOP=1", "-U", user, "-d", db,
              input_text=sql).returncode != 0:
        die("Couldn't update the database password. To start with an empty database instead: "
            "%s volume rm %s" % (docker_cmd(), DB_VOLUME))
    info("Database password updated; existing feeds and feedback are kept.")


# ── Folders and backups ─────────────────────────────────────────────────────

def owned_by_bot(paths):
    for top in paths:
        for root, dirs, files in os.walk(str(top)):
            for name in [root] + [os.path.join(root, n) for n in dirs + files]:
                try:
                    if os.lstat(name).st_uid != BOT_UID:
                        return False
                except OSError:
                    return False
    return True


def prepare_dirs():
    """logs/ and data/ for the bot, backups/ for the dumps. On Linux the bot
    (UID 1000 in its image) must own its folders; Docker Desktop on Windows
    and macOS lets containers write to the folders it shares."""
    bot_dirs = [INSTALL_DIR / "logs", INSTALL_DIR / "data"]
    for folder in bot_dirs:
        folder.mkdir(exist_ok=True)
    if backups_enabled():
        BACKUP_DIR.mkdir(exist_ok=True)
        make_private(BACKUP_DIR, directory=True)
    if not IS_LINUX or owned_by_bot(bot_dirs):
        return
    cmd = ["chown", "-R", "%d:%d" % (BOT_UID, BOT_UID)] + [str(p) for p in bot_dirs]
    if os.geteuid() != 0:
        cmd = ["sudo"] + cmd
    if run(cmd, capture=False).returncode != 0:
        die("Couldn't give logs/ and data/ to the bot's user (UID %d): %s" % (BOT_UID, " ".join(cmd)))


def human_size(size):
    for unit in ("B", "K", "M", "G"):
        if size < 1024 or unit == "G":
            return ("%d%s" % (size, unit)) if unit == "B" else ("%.1f%s" % (size, unit))
        size /= 1024.0


def prune_backups(keep_days):
    """Remove dumps older than keep_days whole days (as `find -mtime +N`)."""
    now = time.time()
    for dump in BACKUP_DIR.glob(BACKUP_PATTERN):
        try:
            if (now - dump.stat().st_mtime) // 86400 > keep_days:
                dump.unlink()
        except OSError:
            pass  # the backup service removes its own old dumps too


def run_backup():
    """One database dump now into backups/, gzipped; returns "<file> (<size>)".
    The dump holds everything in the database, so only you can read it."""
    user, db = env_value("DB_USER", "tausendsassa"), env_value("DB_NAME", "tausendsassa")
    keep_days = backup_keep_days()
    BACKUP_DIR.mkdir(exist_ok=True)
    make_private(BACKUP_DIR, directory=True)
    out = BACKUP_DIR / time.strftime("feedsassa-%Y%m%d-%H%M%S.sql.gz", time.gmtime())
    tmp = out.with_name(out.name + ".partial")
    dump = None
    with tempfile.TemporaryFile() as errors:
        try:
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw,
                                                           compresslevel=6) as packed:
                dump = subprocess.Popen(DOCKER + ["exec", DB_CONTAINER, "pg_dump", "-U", user, "-d", db,
                                                  "--no-owner"], stdout=subprocess.PIPE, stderr=errors)
                shutil.copyfileobj(dump.stdout, packed)
                dump.stdout.close()
                code = dump.wait()
        except OSError as e:  # can't write (disk full, no access) or start docker
            if dump and dump.poll() is None:
                dump.kill()
                dump.wait()
            tmp.unlink(missing_ok=True)
            raise BackupFailed(str(e))
        if code != 0:
            tmp.unlink(missing_ok=True)
            errors.seek(0)
            raise BackupFailed(last_line(errors.read().decode("utf-8", "replace"))
                               or "pg_dump stopped with exit code %d" % code)
    os.replace(str(tmp), str(out))
    prune_backups(keep_days)
    return "%s (%s)" % (out, human_size(out.stat().st_size))


def container_running(name):
    return docker("inspect", "-f", "{{.State.Running}}", name).stdout.strip() == "true"


def backup_before_update():
    """Dump the database the running containers use before they're replaced,
    so an update that goes wrong can be rolled back (DEPLOY.md, section 7).
    The update goes on without it if it fails: the daily dumps still exist."""
    if not backups_enabled() or not container_running(DB_CONTAINER):
        return
    log("Backing up the database before updating")
    try:
        info("Saved " + run_backup())
    except BackupFailed as e:
        warn("The backup before updating failed, so this update has none: %s" % e)


# ── Start and check ─────────────────────────────────────────────────────────

def start_stack():
    log("Building and starting the containers (the first build takes a few minutes)")
    if compose("up", "-d", "--build", "--remove-orphans").returncode != 0:
        die("Docker Compose couldn't start the containers; see its message above.")
    if not backups_enabled() and docker("inspect", BACKUP_CONTAINER).returncode == 0:
        # Taking the profile out doesn't stop a container it started.
        docker("rm", "-f", BACKUP_CONTAINER)
        info("Removed the backup container (backups are off). Dumps already made stay in backups/.")


def clean_old_images():
    """Each update builds new bot and panel images. Remove this project's old
    ones (no container uses them) and build cache unused for a week, so
    updates don't fill the disk. Other projects' images are left alone."""
    project = docker("inspect", "-f", '{{index .Config.Labels "com.docker.compose.project"}}',
                     BOT_CONTAINER).stdout.strip()
    if project:
        result = docker("image", "prune", "-f", "--filter", "label=com.docker.compose.project=" + project)
        if result.returncode == 0:
            info("Removed old images (freed %s)." % last_line(result.stdout).split(": ")[-1])
        else:
            warn("Couldn't remove old images: " + last_line(result.stderr))
    if docker("builder", "prune", "-f", "--filter", "until=168h").returncode != 0:
        warn("Couldn't clean the build cache (%s builder prune)." % docker_cmd())


def wait_for(seconds, what, check):
    deadline = time.monotonic() + seconds
    while True:
        if check():
            info("OK   " + what)
            return True
        if time.monotonic() >= deadline:
            warn("Not confirmed after %ds: %s" % (seconds, what))
            return False
        time.sleep(3)


def panel_answers(port):
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=5)
        try:
            conn.request("GET", "/")
            return conn.getresponse().status in (200, 307)
        finally:
            conn.close()
    except (OSError, ValueError, http.client.HTTPException):
        return False


def running_with_log(container, text):
    """Running, and its current run logged `text`: a line left over from
    before a crash or restart can't pass for a healthy service."""
    state = docker("inspect", "-f", "{{.State.Running}} {{.State.StartedAt}}", container).stdout.split()
    if len(state) != 2 or state[0] != "true":
        return False
    logs = docker("logs", "--since", state[1], container)
    return text in logs.stdout + logs.stderr


def recent_backup():
    """The backup service runs and a dump from the last day exists (it makes
    one a minute after starting when there's none)."""
    if not container_running(BACKUP_CONTAINER):
        return False
    day_ago = time.time() - 86400
    return any(dump.stat().st_mtime > day_ago for dump in BACKUP_DIR.glob(BACKUP_PATTERN))


def check_stack():
    """True when every check passed."""
    log("Checking")
    ok = True
    port = env_value("WEBAPP_PORT", "8081")
    d = docker_cmd()
    ok &= wait_for(90, "web panel answers on 127.0.0.1:%s" % port, lambda: panel_answers(port))
    if not wait_for(90, "bot logged in to Discord", lambda: running_with_log(BOT_CONTAINER, "Logged in as")):
        ok = False
        info("Bot log: %s logs %s --tail 50" % (d, BOT_CONTAINER))
    if tunnel_enabled() and not wait_for(60, "Cloudflare Tunnel connected",
                                         lambda: running_with_log(TUNNEL_CONTAINER, "Registered tunnel connection")):
        ok = False
        info("Tunnel log: %s logs %s --tail 30 (check the token)" % (d, TUNNEL_CONTAINER))
    if backups_enabled() and not wait_for(120, "daily backups run (a dump from the last day in backups/)",
                                          recent_backup):
        ok = False
        info("Backup log: %s logs %s --tail 20" % (d, BACKUP_CONTAINER))
    return ok


def print_summary(keep_days):
    url = env_value("WEBAPP_BASE_URL", DEFAULT_BASE_URL)
    port = env_value("WEBAPP_PORT", "8081")
    d = docker_cmd()
    log("Done. Remaining steps, if not done yet")
    steps = []
    if tunnel_enabled():
        steps.append("Cloudflare dashboard > your tunnel > Public Hostname:\n"
                     "         hostname  %s\n         service   HTTP  webapp:8081" % url.split("://", 1)[-1])
    elif not re.match(r"http://(localhost|127\.0\.0\.1)[:/]", url + "/"):
        steps.append("Publish the panel (127.0.0.1:%s) at %s through a tunnel or reverse proxy." % (port, url))
    steps.append("Discord Developer Portal > OAuth2 > Redirects, add:\n         %s/auth/callback" % url)
    steps.append("Invite the bot:\n         https://discord.com/oauth2/authorize?client_id=%s&permissions=%d"
                 "&scope=bot%%20applications.commands" % (env_value("DISCORD_CLIENT_ID"), INVITE_PERMISSIONS))
    steps.append("Open %s and log in with Discord." % url)
    for number, step in enumerate(steps, 1):
        print("    %d. %s" % (number, step))
    if IS_WINDOWS or IS_MAC:
        print()
        info("The bot runs only while Docker Desktop runs: turn on Settings > General >")
        info("'Start Docker Desktop when you sign in', and keep this computer on and awake.")
    if backups_enabled():
        backups = ("daily and before each update, in %s, %d days kept.\n"
                   "                    Copy them off this computer too (DEPLOY.md, section 7)." % (BACKUP_DIR, keep_days))
    else:
        backups = "off (COMPOSE_PROFILES has no 'backup')"
    print()
    for label, value in (("Update later:", setup_cmd()),
                         ("Logs:", "%s logs -f %s" % (d, BOT_CONTAINER)),
                         ("Status:", "%s compose ps   (in %s)" % (d, INSTALL_DIR)),
                         ("Backups:", backups),
                         ("Backup now:", setup_cmd() + " backup")):
        print("    %-15s %s" % (label, value))


# ── Main ────────────────────────────────────────────────────────────────────

def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="setup.py", description="Install or update Feedsassa with Docker on Windows, macOS or Linux.")
    parser.add_argument("command", nargs="?", choices=("install", "backup"), default="install",
                        help="install (the default) installs or updates; backup makes one database backup now")
    parser.add_argument("--branch", default=os.environ.get("BRANCH") or "main",
                        help="branch to deploy (default main, or $BRANCH)")
    parser.add_argument("--no-backups", action="store_true",
                        help="first run only: no daily database backups")
    return parser.parse_args(argv)


def backup_now():
    if not ENV_FILE.exists():
        die("There's no .env yet: run the setup first (%s)." % setup_cmd())
    if not container_running(DB_CONTAINER):
        die("The database container (%s) isn't running. Start it with: %s compose up -d   (in %s)"
            % (DB_CONTAINER, docker_cmd(), INSTALL_DIR))
    try:
        info("Saved " + run_backup())
    except BackupFailed as e:
        die("The backup failed: %s" % e)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    args = parse_args(argv)
    enable_colors()
    check_clone()
    find_docker()
    if args.command == "backup":
        backup_now()
        return 0
    ensure_docker_at_boot()
    before = script_version()
    update_code(args.branch)
    rerun_if_updated(before, argv)
    new_env = write_env(args.no_backups)
    keep_days = backup_keep_days()
    check_legal_backups(keep_days)
    sync_db_password(new_env)
    prepare_dirs()
    backup_before_update()
    start_stack()
    clean_old_images()
    ok = check_stack()
    print_summary(keep_days)
    if not ok:
        warn("Some checks didn't pass yet; see the hints above. Re-running this script is safe.")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SetupError as error:
        print(paint("1;31", "ERROR:") + " " + str(error), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        sys.exit(130)
