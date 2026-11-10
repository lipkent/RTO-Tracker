# venv Auto-Healing & Boot Resilience

## Problem

Two related failure modes hit this project in practice:

1. **Python upgrades break the venv.** When Homebrew upgrades Python (e.g.
   3.14.8 → 3.15.0), an existing venv can become incompatible — it was built
   against the old interpreter's site-packages layout.

2. **The real incident (2026-11-10): wrong Python used to rebuild the venv.**
   An OS update + laptop restart triggered this exact failure:
   - `launchctl` runs LaunchAgents with a **minimal environment PATH**
     (`/usr/bin:/bin:/usr/sbin:/sbin`) — it does **not** include
     `/opt/homebrew/bin`, regardless of what's in your interactive shell's
     `~/.zshrc`.
   - The old health-check script rebuilt the venv using
     `subprocess.run(["/usr/bin/env", "python3", "-m", "venv", ...])`.
     Under launchd's PATH, `python3` resolves to
     **`/Library/Developer/CommandLineTools/usr/bin/python3` (version 3.9.6)**
     — not Homebrew's Python 3.15 — because `/usr/bin/env` only ever follows
     `$PATH`.
   - This created a venv whose `bin/python3` symlinks straight to
     CommandLineTools' Python. That binary hits `PermissionError: Operation
     not permitted` reading `pyvenv.cfg` under a headless launchd context
     (no Full Disk Access grant for that binary), so the main tracker process
     crashed on every restart attempt — a silent crash loop with no useful
     error in `rto_tracker.log` itself (only in `launchd_stderr.log`).

With sleep-mode laptops, #1 alone could go unnoticed for days. #2 is worse:
it surfaces **immediately** on any reboot/restart following an OS update,
exactly when you'd expect LaunchAgents to "just work."

## Solution: Boot-Time + Periodic Auto-Recovery

### Layer 1: Run at every boot/login
`com.datadog.rto-tracker-healthcheck.plist` sets `RunAtLoad: true`, so the
health check runs immediately whenever the Mac boots or the user logs in —
not just on its 6-hour timer. This is what specifically protects against
"OS update + restart" breaking things silently.

### Layer 2: Periodic check every 6 hours
`StartInterval: 21600` — catches a Python upgrade that happens while the
Mac is awake and running, even through sleep/wake cycles, without needing a
reboot to trigger a check.

### The critical fix: never resolve `python3` through PATH
`venv_health_check.py` always uses an **absolute path** to a stable Homebrew
symlink (`/opt/homebrew/bin/python3`, which Homebrew repoints on every
`brew upgrade python@X` but never deletes) for both:
- checking the "true" system Python version, and
- rebuilding the venv (`stable_python -m venv ...`)

It never uses `/usr/bin/env python3` or a bare `python3` — eliminating the
exact failure mode above regardless of what environment launchd provides.

### Self-healing is also environment-independent
The health check script relies on **only the standard library**
(`subprocess`, `pathlib`, `datetime`) — no third-party imports — so it can
never be broken by the very venv corruption it's meant to fix. It is also
invoked directly via its absolute Homebrew path in the LaunchAgent
(`ProgramArguments`), with no `/bin/bash -c` wrapper — removing another
variable that was previously observed to intermittently hit
"Operation not permitted" under launchd (likely a TCC check tied to the
specific binary identity of `/bin/bash` itself in that headless context).

### Immediate restart after fixing
After rebuilding, the script runs
`launchctl kickstart -k gui/<uid>/com.datadog.rto-tracker` so the fix takes
effect immediately instead of waiting for launchd's next automatic retry.
If the main job was already crash-looping, launchd may throttle/backoff and
the `kickstart` call can time out — this is logged but not treated as an
error, because launchd's own `KeepAlive: true` will bring the job back up on
its own shortly afterward (observed recovery time: ~15–30 seconds).

## Files

| File | Purpose |
|---|---|
| `venv_health_check.py` | Detects venv/Python mismatch, rebuilds venv, restarts main job |
| `com.datadog.rto-tracker-healthcheck.plist` | Runs the check at boot (`RunAtLoad`) + every 6h (`StartInterval`) |
| `com.datadog.rto-tracker.plist` | Main tracker job — invokes `.venv/bin/python3 main.py start` directly |

## How It Works

```
OS update installs + laptop restarts
  ↓
Login → BOTH LaunchAgents fire via RunAtLoad
  ├─ com.datadog.rto-tracker        → tries to start, may crash if venv is stale/broken
  └─ com.datadog.rto-tracker-healthcheck → runs immediately (RunAtLoad)
       ├─ Checks real Python version via /opt/homebrew/bin/python3 (absolute path, PATH-independent)
       ├─ Checks venv's python3 version + whether it can import click/google.auth/objc
       ├─ If broken: rm -rf .venv, rebuild with the SAME absolute Homebrew path, reinstall deps
       └─ launchctl kickstart -k the main job (or let KeepAlive retry pick it up within ~30s)
  ↓
Main tracker comes up on the freshly rebuilt, correct-Python venv ✅
```

This closes the gap for **both** failure modes: a plain Python version bump
(caught within 6 hours) and the more acute "wrong interpreter used to build
the venv at all" failure that a reboot can trigger on the spot.

## Testing & Verification

```bash
# Watch health checks
tail -f ~/.rto_tracker/venv_health_check.log

# Verify both LaunchAgents are loaded (exit code 0 = healthy, blank = not loaded)
launchctl list | grep rto-tracker

# Force an immediate health check (e.g. after a suspected OS update)
launchctl kickstart -k gui/$(id -u)/com.datadog.rto-tracker-healthcheck
```

This exact recovery path was verified end-to-end by reproducing the real
November 10 failure: forcing the venv's `bin/python3` symlink to point at
CommandLineTools' Python 3.9.6 (matching the actual corrupted `pyvenv.cfg`
found that morning), confirming the main process crashed with the same
`PermissionError: Operation not permitted` reading `pyvenv.cfg`, then
confirming the health check detected it (`venv=3.9.6` vs `system=3.15.0`),
rebuilt the venv using the absolute Homebrew path, and the main tracker came
back up automatically.

## Recovery Behavior

| Event | Behavior |
|-------|----------|
| Python upgraded via Homebrew | Health check catches it within 6 hours, rebuilds silently |
| OS update + reboot corrupts venv | Health check catches it immediately at next login (`RunAtLoad`) |
| Main process crash-looping | `launchctl kickstart` attempted; falls back to launchd's own `KeepAlive` retry (~15-30s) |
| Mac sleeps for days | Health check still fires on wake per its schedule |
| Health check script itself | Pure stdlib + absolute paths — cannot be broken by the venv corruption it fixes |

## Maintenance

- No manual intervention needed — fully automated at boot and every 6 hours
- All actions logged to `~/.rto_tracker/venv_health_check.log`
- Rebuild takes ~5-10 seconds

## Future: If Python Pinning Is Wanted

To prevent Homebrew upgrades from touching this project's Python at all,
consider `pyenv` with a `.python-version` file pinning an exact version.
Not required — the auto-heal above handles upgrades regardless — but it
would reduce how often a rebuild is needed in the first place.
