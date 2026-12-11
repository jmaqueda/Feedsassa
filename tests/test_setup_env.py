"""deploy/setup-ubuntu.sh's step for an existing .env, without a server: an
.env written before BOT_API_SECRET existed gets a generated one appended
(64 hex characters, on its own line even when the file's last line has no
newline), and nothing else in the file changes, its mode included. An .env
that has the line is left exactly as it is; an empty value stops the update
with an error naming it. The value never shows in the script's output.

The script is sourced (main only runs when it's executed) with INSTALL_DIR
pointed at a temporary folder, and a stand-in `sudo` when not run as root.

Run: python tests/test_setup_env.py /path/to/Tausendsassa  (needs bash)
"""
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
SCRIPT = REPO / "deploy" / "setup-ubuntu.sh"

if not shutil.which("bash"):
    print("SKIPPED: needs bash")
    sys.exit(0)

ok_count = 0


def check(cond, msg):
    global ok_count
    if not cond:
        raise AssertionError(msg)
    ok_count += 1
    print("  ok -", msg)


WORK = Path(tempfile.mkdtemp())
FAKE_BIN = WORK / "bin"
FAKE_BIN.mkdir()
(FAKE_BIN / "sudo").write_text('#!/bin/sh\nexec "$@"\n')
(FAKE_BIN / "sudo").chmod(0o755)

# Every key check_existing_env requires (none of them real), tunnel and legal
# settings included so it prints no hints.
FULL = ("DISCORD_TOKEN=token\nDB_PASSWORD=dbpass\nBOT_OWNER_ID=1\nDISCORD_CLIENT_ID=2\n"
        "DISCORD_CLIENT_SECRET=clientsecret\nWEBAPP_SECRET_KEY=sessionkey\n"
        "WEBAPP_BASE_URL=https://panel.example\nCOMPOSE_PROFILES=tunnel\nCLOUDFLARE_TUNNEL_TOKEN=tunnel\n"
        "LEGAL_CONTACT=a\nLEGAL_LOCATION=b\nLEGAL_BACKUPS=c\n")
SECRET_LINE = re.compile(r"^BOT_API_SECRET=([0-9a-f]{64})$", re.M)


def run(env_text, step):
    """Run `step` (a function of the script) on an .env holding env_text.
    Returns (process, .env text afterwards, .env mode afterwards)."""
    folder = Path(tempfile.mkdtemp(dir=WORK))
    env_file = folder / ".env"
    env_file.write_bytes(env_text.encode())
    env_file.chmod(0o600)
    proc = subprocess.run(
        ["bash", "-c", 'source "$SCRIPT" && INSTALL_DIR="$FOLDER" && ' + step],
        env={**os.environ, "PATH": f"{FAKE_BIN}:{os.environ.get('PATH', '')}",
             "SCRIPT": str(SCRIPT), "FOLDER": str(folder)},
        capture_output=True, text=True, timeout=60)
    return proc, env_file.read_bytes().decode(), stat.S_IMODE(env_file.stat().st_mode)


def secrets_in(text):
    return SECRET_LINE.findall(text)


print("an .env without BOT_API_SECRET: one is added, nothing else changes")
proc, after, mode = run(FULL, "add_bot_api_secret")
found = secrets_in(after)
check(proc.returncode == 0 and len(found) == 1, "one generated BOT_API_SECRET, 64 hex characters")
check(after.startswith(FULL) and after == FULL + "\n# Shared secret the web panel sends to the bot API "
      "(generated)\nBOT_API_SECRET=" + found[0] + "\n", "appended after the existing lines, which are untouched")
check(mode == 0o600, "the file's mode stays 600 (%o)" % mode)
check("Added a generated BOT_API_SECRET" in proc.stdout, "the script says it added one")
check(found[0] not in proc.stdout + proc.stderr, "the value itself isn't printed")
_, again, _ = run(FULL, "add_bot_api_secret")
check(secrets_in(again) != found, "a new random value each time")

print("the last line without a newline: the secret still gets its own line")
proc, after, _ = run(FULL.rstrip("\n"), "add_bot_api_secret")
check(proc.returncode == 0 and re.search(r"^LEGAL_BACKUPS=c$", after, re.M) and len(secrets_in(after)) == 1,
      "LEGAL_BACKUPS keeps its value and BOT_API_SECRET is on a line of its own")

print("an .env that has the line: left exactly as it is")
existing = FULL + "BOT_API_SECRET=" + "ab" * 32 + "\n"
proc, after, _ = run(existing, "add_bot_api_secret")
check(proc.returncode == 0 and after == existing and "Added" not in proc.stdout, "unchanged, nothing said")

print("check_existing_env, the update's .env step")
proc, after, _ = run(FULL, "check_existing_env")
check(proc.returncode == 0 and len(secrets_in(after)) == 1, "an old .env passes, with a secret added")
proc2, after2, _ = run(after, "check_existing_env")
check(proc2.returncode == 0 and after2 == after, "the next update changes nothing (no second line)")
proc, after, _ = run(FULL + "BOT_API_SECRET=\n", "check_existing_env")
check(proc.returncode != 0 and "BOT_API_SECRET" in proc.stderr and after == FULL + "BOT_API_SECRET=\n",
      "an empty BOT_API_SECRET stops the update with an error naming it, and isn't filled in silently")

shutil.rmtree(WORK, ignore_errors=True)
print(f"\nALL PASSED ({ok_count} checks)")
