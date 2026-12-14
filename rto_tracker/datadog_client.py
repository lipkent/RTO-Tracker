"""Push RTO metrics to Datadog via the HTTP API."""

import logging
import time
from datetime import date, timedelta

from .calculations import MonthMetrics, calculate_month, current_month_block_for
from .config import get_datadog_targets, get_user_tag_value, load_config
from .state import load_state

log = logging.getLogger(__name__)


def _send_metrics(metrics: list[dict], api_key: str, site: str):
    """POST a batch of gauge metrics to the Datadog v2 metrics API."""
    import json
    import urllib.request

    url = f"https://api.{site}/api/v2/series"
    payload = json.dumps({"series": metrics}).encode()
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "DD-API-KEY": api_key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status not in (200, 202):
                log.error("Datadog push failed — HTTP %d", resp.status)
    except Exception as e:
        log.error("Datadog push error: %s", e)
        raise


def _build_series(name: str, value: float, tags: list[str]) -> dict:
    return {
        "metric": name,
        "type": 3,  # gauge
        "points": [{"timestamp": int(time.time()), "value": value}],
        "tags": tags,
    }


def push_metrics(month_metrics: MonthMetrics | None = None, update_sheet: bool = True,
                 only_org: str | None = None):
    """Push all 14 RTO metrics to every configured Datadog org.  Calculates current month if not provided.

    update_sheet: pass False when pushing a month block that does not contain
    today (e.g. the previous-month catch-up in push_all_months) — that call's
    wifi_minutes_today would be 0 (today isn't in that block), and update_sheet()
    rebuilds every row for the whole year, so it would clobber today's correct
    WiFi value that the current-month call already wrote.

    only_org: push to just this org name ("primary" or a datadog_extra_orgs name).
    """
    cfg = load_config()
    targets = get_datadog_targets(cfg)
    if only_org:
        targets = [t for t in targets if t["name"] == only_org]
    if not targets:
        log.warning("No Datadog API key set%s — skipping push",
                    f" for org {only_org}" if only_org else "")
        return

    today = date.today()

    if month_metrics is None:
        year, month = current_month_block_for(today)
        month_metrics = calculate_month(year, month, today)

    m = month_metrics
    base_tags = list(cfg.get("datadog_tags", ["office:ams"])) + [
        f"month:{m.year}-{m.month:02d}",
        f"year:{m.year}",
    ]
    # Per-user tag so dashboards in shared orgs only pick up this person's series
    user = get_user_tag_value(cfg)
    if user:
        base_tags.append(f"user:{user}")

    series = [
        _build_series("rto.base_working_days",      m.base_working_days,      base_tags),
        _build_series("rto.out_days",               m.out_days,               base_tags),
        _build_series("rto.in_office_days",         m.in_office_days,         base_tags),
        _build_series("rto.adjusted_working_days",  m.adjusted_working_days,  base_tags),
        _build_series("rto.expected_days",          m.expected_days,          base_tags),
        _build_series("rto.attendance_pct",         m.attendance_pct,         base_tags),
        _build_series("rto.remaining_working_days", m.remaining_working_days, base_tags),
        _build_series("rto.days_still_needed",      m.days_still_needed,      base_tags),
        _build_series("rto.can_make_target",        m.can_make_target,        base_tags),
        _build_series("rto.target_met",             m.target_met,             base_tags),
        _build_series("rto.in_office_today",        m.in_office_today,        base_tags),
        _build_series("rto.status_today",           m.status_today,           base_tags),
        _build_series("rto.wifi_minutes_today",     m.wifi_minutes_today,     base_tags),
        _build_series("rto.wfh_days",               m.wfh_days,               base_tags),
    ]

    # One org failing (bad key, outage) must not stop the others
    pushed_any = False
    for t in targets:
        try:
            _send_metrics(series, t["api_key"], t["site"])
            log.info("Pushed %d RTO metrics to org %s (month %d-%02d)",
                     len(series), t["name"], m.year, m.month)
            pushed_any = True
        except Exception:
            log.error("Failed to push metrics to org %s — will retry on next scheduled push", t["name"])

    if not pushed_any:
        return

    # ── Update Google Sheet ───────────────────────────────────────────────────
    if update_sheet:
        try:
            from .gdrive_export import update_sheet as _update_sheet
            _update_sheet(today_wifi_minutes=m.wifi_minutes_today)
        except Exception as e:
            log.warning("Google Sheet update skipped: %s", e)


def push_all_months():
    """Recalculate and push metrics for the current month and, if needed, the previous one."""
    today = date.today()
    year, month = current_month_block_for(today)

    # Load state once and reuse for both calculate_month() calls below,
    # instead of each one re-reading state.json from disk independently.
    state = load_state()

    push_metrics(calculate_month(year, month, today, state=state))   # contains today — updates the Sheet

    # Also push previous month if we're in the first week (split-week spillover).
    # update_sheet=False: this block doesn't contain today, so its wifi_minutes_today
    # would be 0 and would overwrite today's correct value in the Sheet.
    if today.day <= 7:
        prev = date(year, month, 1) - timedelta(days=1)
        push_metrics(calculate_month(prev.year, prev.month, today, state=state), update_sheet=False)


def backfill_months(start_year: int, start_month: int, only_org: str | None = None) -> list[str]:
    """Re-push every month block from start_year-start_month up to the current one.

    Points are stamped "now", which is fine: the dashboards read these with
    year-to-date widgets filtered by the month: tag, so each month's latest
    values still land under the right month. Datadog would reject points
    timestamped more than an hour in the past anyway.

    Returns the list of months pushed (YYYY-MM).
    """
    today = date.today()
    end_year, end_month = current_month_block_for(today)
    state = load_state()

    pushed = []
    y, mo = start_year, start_month
    while (y, mo) <= (end_year, end_month):
        # update_sheet=False — the Sheet is rebuilt from state by the regular push
        push_metrics(calculate_month(y, mo, today, state=state),
                     update_sheet=False, only_org=only_org)
        pushed.append(f"{y}-{mo:02d}")
        y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
    return pushed


def update_dashboard_month_filter() -> bool:
    """
    Update each org's Datadog dashboard 'month' template variable default to the
    current month block. Uses current_month_block_for() so split-week days
    (e.g. June 29 assigned to July's block) are handled correctly.

    Requires, per org:
      - Datadog API key (Keychain)
      - Datadog App key (Keychain)
      - dashboard id (datadog_dashboard_id, or "dashboard_id" in datadog_extra_orgs)

    Returns False if any org's update failed (so the caller can retry), True
    otherwise. Orgs skipped for a missing app key or dashboard id don't count
    as failures — retrying wouldn't help.
    """
    cfg = load_config()
    today = date.today()
    year, month = current_month_block_for(today)
    month_value = f"{year}-{month:02d}"

    all_ok = True
    for t in get_datadog_targets(cfg, with_app_key=True):
        if not t["app_key"]:
            log.warning("Datadog App key not set for org %s — skipping dashboard update", t["name"])
            continue
        if not t["dashboard_id"]:
            log.warning("No dashboard id set for org %s — skipping dashboard update", t["name"])
            continue
        if not _update_dashboard_month(t["api_key"], t["app_key"], t["site"], t["dashboard_id"],
                                       month_value, org_name=t["name"]):
            all_ok = False
    return all_ok


def _update_dashboard_month(api_key: str, app_key: str, site: str, dashboard_id: str,
                            month_value: str, org_name: str = "") -> bool:
    """Set the dashboard's month default. Returns True on success or if already set, False on failure."""
    import json
    import urllib.request

    headers = {
        "Content-Type": "application/json",
        "DD-API-KEY": api_key,
        "DD-APPLICATION-KEY": app_key,
    }
    url = f"https://api.{site}/api/v1/dashboard/{dashboard_id}"

    try:
        # Step 1: GET current dashboard definition
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            dashboard = json.loads(resp.read())

        # Step 2: Update the 'month' template variable default value
        updated = False
        for tv in dashboard.get("template_variables", []):
            if tv.get("name") == "month":
                # Newer dashboards store the selection as a "defaults" list,
                # older ones as a single "default" string
                if "defaults" in tv:
                    if tv["defaults"] == [month_value]:
                        log.debug("Dashboard month filter already set to %s", month_value)
                        return True
                    tv["defaults"] = [month_value]
                    tv.pop("default", None)
                else:
                    if tv.get("default") == month_value:
                        log.debug("Dashboard month filter already set to %s", month_value)
                        return True
                    tv["default"] = month_value
                updated = True
                break

        if not updated:
            log.warning("Dashboard has no 'month' template variable — skipping update")
            return True

        # Step 3: PUT updated dashboard back
        req = urllib.request.Request(
            url,
            data=json.dumps(dashboard).encode(),
            headers=headers,
            method="PUT",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status in (200, 202):
                log.info("Dashboard month filter updated to %s (org %s)", month_value, org_name or "?")
                return True
            log.error("Dashboard update failed for org %s — HTTP %d", org_name or "?", resp.status)
            return False

    except Exception as e:
        log.error("Failed to update dashboard month filter for org %s: %s", org_name or "?", e)
        return False
