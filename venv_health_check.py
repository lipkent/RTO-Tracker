#!/usr/bin/env python3
"""
venv health check & auto-recovery.

Runs standalone via the stable Homebrew python3 symlink (NOT via .venv/bin/python3
and NOT via /usr/bin/env) so it keeps working even if:
  - the venv's pyvenv.cfg gets corrupted (e.g. after an OS update resets Python's
    "home" path or Homebrew re-links a different Python version)
  - the venv's own python3 binary fails to start at all

Invoked two ways:
  1. At every boot/login (RunAtLoad in the healthcheck LaunchAgent)
  2. Every 6 hours (StartInterval), to catch Python upgrades during sleep/wake

On detecting a problem, it rebuilds the venv and restarts the main tracker job
so the fix takes effect immediately instead of waiting for a crash-loop retry.
"""

import subprocess
import sys
import os
from pathlib import Path
from datetime import datetime

REPO_ROOT = Path(__file__).parent
VENV_PATH = REPO_ROOT / ".venv"
LOG_FILE = Path.home() / ".rto_tracker" / "venv_health_check.log"
MAIN_JOB_LABEL = "com.datadog.rto-tracker"

# Stable Homebrew symlink — survives `brew upgrade python@X`, independent of venv.
STABLE_PYTHON_CANDIDATES = [
    "/opt/homebrew/bin/python3",
    "/usr/local/bin/python3",  # Intel Homebrew prefix
]


def log(msg: str):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_FILE, "a") as f:
        f.write(f"{timestamp} {msg}\n")
    print(msg)


def find_stable_python() -> str:
    for candidate in STABLE_PYTHON_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    return sys.executable  # fallback: whatever is running this script


def get_version(python_bin: str) -> str:
    try:
        result = subprocess.run([python_bin, "--version"],
                               capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            return result.stdout.strip().split()[-1]
    except Exception:
        pass
    return "error"


def venv_can_start() -> bool:
    """Can the venv's own python3 even launch and import essentials?"""
    venv_python = VENV_PATH / "bin" / "python3"
    if not venv_python.exists():
        return False
    try:
        result = subprocess.run(
            [str(venv_python), "-c", "import click, google.auth, objc"],
            capture_output=True, text=True, timeout=10
        )
        return result.returncode == 0
    except Exception:
        return False


def rebuild_venv(stable_python: str) -> bool:
    log("🔄 Rebuilding venv...")
    try:
        subprocess.run(["rm", "-rf", str(VENV_PATH)], check=True)
        log("  ✓ Removed old venv")

        subprocess.run([stable_python, "-m", "venv", str(VENV_PATH)],
                       check=True, capture_output=True, text=True)
        log("  ✓ Created new venv")

        pip = str(VENV_PATH / "bin" / "pip")
        req_file = REPO_ROOT / "requirements.txt"
        if req_file.exists():
            subprocess.run([pip, "install", "-q", "-r", str(req_file)],
                           check=True, capture_output=True, text=True)
            log("  ✓ Installed requirements.txt")
        else:
            packages = ["click", "pyobjc-core", "pyobjc-framework-CoreWLAN",
                       "google-auth-oauthlib", "google-auth-httplib2",
                       "google-api-python-client"]
            subprocess.run([pip, "install", "-q"] + packages,
                           check=True, capture_output=True, text=True)
            log("  ✓ Installed fallback package list")

        log("✅ venv rebuild complete")
        return True
    except subprocess.CalledProcessError as e:
        log(f"❌ venv rebuild failed: {e.stderr if e.stderr else e}")
        return False
    except Exception as e:
        log(f"❌ venv rebuild failed: {e}")
        return False


def restart_main_job():
    """
    Kick the main tracker job so recovery takes effect immediately.

    If the job was crash-looping (e.g. it kept failing on the broken venv),
    launchd throttles restarts and `kickstart` can block until the backoff
    window clears — so a timeout here is not a failure, just means launchd's
    own KeepAlive will bring it back up shortly on its own.
    """
    try:
        uid = os.getuid()
        subprocess.run(
            ["launchctl", "kickstart", "-k", f"gui/{uid}/{MAIN_JOB_LABEL}"],
            check=True, capture_output=True, text=True, timeout=30
        )
        log(f"✅ Restarted {MAIN_JOB_LABEL}")
    except subprocess.TimeoutExpired:
        log(f"ℹ️  {MAIN_JOB_LABEL} restart request timed out (likely launchd backoff from "
            f"the earlier crash loop) — launchd's own KeepAlive will bring it back up shortly")
    except Exception as e:
        log(f"⚠️  Could not restart {MAIN_JOB_LABEL} (will pick up fix on its own next retry): {e}")


def main():
    os.makedirs(LOG_FILE.parent, exist_ok=True)

    stable_python = find_stable_python()
    system_ver = get_version(stable_python)
    venv_ver = get_version(str(VENV_PATH / "bin" / "python3"))
    healthy = venv_can_start()

    log(f"📊 Health check: system={system_ver} (via {stable_python}), venv={venv_ver}, venv_healthy={healthy}")

    needs_rebuild = (
        venv_ver in ("error",) or
        venv_ver != system_ver or
        not healthy
    )

    if needs_rebuild:
        log(f"⚠️  Issue detected — venv_ver={venv_ver}, system_ver={system_ver}, healthy={healthy}")
        if rebuild_venv(stable_python):
            restart_main_job()
        else:
            log("❌ Recovery failed — manual intervention needed")
            sys.exit(1)
    else:
        log("✅ venv is healthy — no action needed")


if __name__ == "__main__":
    main()
