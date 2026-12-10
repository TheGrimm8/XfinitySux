"""Persistence: settings + runtime state as JSON, history in SQLite."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time

from discord import valid_webhook

log = logging.getLogger("store")

DATA_DIR = os.environ.get("DATA_DIR", "/data")

# ---------------------------------------------------------------------------
# Settings: (key, default, type, min, max, group, label, help)
# ---------------------------------------------------------------------------
SETTINGS_SCHEMA = [
    # Modem & network
    ("switch_entity", "", "entity", None, None, "Modem",
     "Modem power switch", "Smart plug/switch the modem is plugged into."),
    ("gateway_ip", "192.168.1.1", "str", None, None, "Modem",
     "Router (UDM) IP",
     "Used to tell LAN problems from internet problems. If the add-on can't reach "
     "this, it never restarts the modem. Leave blank to skip the check."),
    ("primary_url", "https://speed.cloudflare.com/__down?bytes=2000000", "str", None, None,
     "Modem", "Primary test URL", "Large file / speed-test endpoint."),
    ("secondary_url", "https://ash-speed.hetzner.com/100MB.bin", "str", None, None,
     "Modem", "Secondary test URL",
     "Different provider, used to confirm before restarting. Must support HTTP Range."),
    ("threshold_mbps", 2.0, "float", 0.1, 100, "Detection",
     "Degraded below (Mbit/s)", "Healthy lines test at tens–hundreds of Mbit/s on this test."),
    # Quick checks
    ("canary_enabled", True, "bool", None, None, "Detection",
     "Quick checks", "Small download every few seconds for sub-30-second detection."),
    ("canary_interval_s", 5, "int", 2, 300, "Detection",
     "Quick check every (s)", None),
    ("canary_bytes", 50000, "int", 10000, 1000000, "Detection",
     "Quick check size (bytes)", None),
    ("canary_timeout_s", 3.0, "float", 1, 30, "Detection",
     "Quick check must finish within (s)", None),
    ("canary_failures_required", 2, "int", 1, 20, "Detection",
     "Failed quick checks before confirming", None),
    # Full tests
    ("full_interval_min", 10, "int", 1, 240, "Detection",
     "Full test every (min)", "Catches partial slowdowns the quick check can't see."),
    ("full_bytes", 2000000, "int", 100000, 50000000, "Detection",
     "Full test size (bytes)", None),
    ("full_timeout_s", 20, "int", 3, 120, "Detection",
     "Full test time limit (s)", None),
    ("full_bad_required", 2, "int", 1, 20, "Detection",
     "Slow full tests before confirming", None),
    ("confirm_timeout_s", 6, "int", 2, 60, "Detection",
     "Confirmation test time limit (s)", "Shorter = faster reaction once a problem is suspected."),
    # Restart
    ("off_seconds", 20, "int", 5, 300, "Restart",
     "Power off for (s)", None),
    ("boot_wait_s", 180, "int", 30, 1800, "Restart",
     "Wait before testing after power-on (s)",
     "Cable modems need ~2–6 min to boot and register."),
    ("recovery_timeout_min", 12, "int", 1, 60, "Restart",
     "Give up waiting for recovery after (min)", None),
    ("settle_s", 60, "int", 0, 1800, "Restart",
     "Settle time after recovery (s)", None),
    ("backoff_base_min", 15, "int", 1, 720, "Restart",
     "Backoff after a restart that didn't help (min)", "Doubles each time."),
    ("backoff_max_min", 120, "int", 1, 1440, "Restart",
     "Maximum backoff (min)", None),
    ("stable_reset_min", 30, "int", 1, 1440, "Restart",
     "Backoff resets after healthy for (min)",
     "Restarts only stop counting toward backoff once the line stays healthy this long."),
    ("failsafe_keep_on", True, "bool", None, None, "Restart",
     "Never leave modem off", "Turn the switch back on if it's off outside a restart."),
    ("failsafe_off_s", 120, "int", 30, 3600, "Restart",
     "…if off for longer than (s)", None),
    # Notifications
    ("notify_persistent", True, "bool", None, None, "Notifications",
     "HA notification", "Show a persistent notification in Home Assistant."),
    ("notify_service", "", "str", None, None, "Notifications",
     "Notify service", "e.g. mobile_app_my_phone (without notify.)"),
    ("history_days", 30, "int", 1, 365, "Notifications",
     "Keep history (days)", None),
    # Discord
    ("discord_webhook_url", "", "secret", None, None, "Discord",
     "Webhook URL",
     "Discord channel → Edit Channel → Integrations → Webhooks → New Webhook → Copy Webhook URL. "
     "Leave blank to turn Discord off."),
    ("discord_mention", "", "str", None, None, "Discord",
     "Ping (optional)",
     "Your Discord user ID to get pinged on recovery (Settings → Advanced → Developer Mode, "
     "then right-click your name → Copy User ID). Use role:ID for a role."),
    ("discord_on_recovery", True, "bool", None, None, "Discord",
     "Internet back", "When the internet is confirmed back after an outage, with how long it was down."),
    ("discord_on_restart", False, "bool", None, None, "Discord",
     "Restart started",
     "When a restart begins. The internet is down then, so this usually arrives together with the recovery message."),
    ("discord_on_problems", True, "bool", None, None, "Discord",
     "Problems",
     "Modem switch unreachable, modem found switched off, or a restart that didn't help."),
]

DEFAULTS = {k: d for k, d, *_ in SETTINGS_SCHEMA}
_TYPES = {k: t for k, _, t, *_ in SETTINGS_SCHEMA}
_BOUNDS = {k: (lo, hi) for k, _, _, lo, hi, *_ in SETTINGS_SCHEMA}


def schema_for_ui() -> list[dict]:
    return [
        {"key": k, "default": d, "type": t, "min": lo, "max": hi,
         "group": g, "label": lab, "help": hlp}
        for k, d, t, lo, hi, g, lab, hlp in SETTINGS_SCHEMA
    ]


def _coerce(key: str, value):
    t = _TYPES[key]
    if t == "bool":
        if isinstance(value, str):
            return value.lower() in ("1", "true", "on", "yes")
        return bool(value)
    if t in ("int", "float"):
        v = float(value)
        lo, hi = _BOUNDS[key]
        if lo is not None and v < lo:
            raise ValueError(f"{key} must be ≥ {lo}")
        if hi is not None and v > hi:
            raise ValueError(f"{key} must be ≤ {hi}")
        return int(round(v)) if t == "int" else v
    v = str(value).strip()
    if key == "discord_webhook_url" and v and not valid_webhook(v):
        raise ValueError("That doesn't look like a Discord webhook URL "
                         "(https://discord.com/api/webhooks/…)")
    if key == "switch_entity" and v and not v.startswith("switch."):
        raise ValueError("Pick a switch.* entity")
    if key.endswith("_url") and v and not v.startswith(("http://", "https://")):
        raise ValueError(f"{key} must start with http:// or https://")
    return v


class JsonFile:
    def __init__(self, name: str, defaults: dict):
        self.path = os.path.join(DATA_DIR, name)
        self.defaults = defaults
        self._lock = threading.Lock()
        self._data = dict(defaults)
        try:
            with open(self.path) as f:
                loaded = json.load(f)
            self._data.update({k: v for k, v in loaded.items() if k in defaults})
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("Could not read %s, using defaults", self.path)

    def get(self) -> dict:
        with self._lock:
            return dict(self._data)

    def update(self, **changes) -> dict:
        with self._lock:
            self._data.update(changes)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self._data, f, indent=2)
            os.replace(tmp, self.path)
            return dict(self._data)


class Settings(JsonFile):
    def __init__(self):
        super().__init__("settings.json", DEFAULTS)

    def validate_and_update(self, changes: dict) -> dict:
        clean = {}
        for k, v in changes.items():
            if k in DEFAULTS:
                clean[k] = _coerce(k, v)
        merged = {**self.get(), **clean}
        if merged["backoff_max_min"] < merged["backoff_base_min"]:
            raise ValueError("Maximum backoff must be ≥ the base backoff")
        return self.update(**clean)


STATE_DEFAULTS = {
    "auto_restart": True,
    "consecutive_restarts": 0,
    "total_restarts": 0,
    "last_restart_ts": 0.0,
    "cycle_in_progress": False,
    # Open outage: {start, confirmed, restarts: [ts…], manual, reason} or None
    "outage": None,
}


class State(JsonFile):
    def __init__(self):
        super().__init__("state.json", STATE_DEFAULTS)


class History:
    """checks: one row per full/confirm/recovery test and per failed quick check.
    events: human-readable log (restarts, recoveries, failsafes...)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(os.path.join(DATA_DIR, "history.db"), check_same_thread=False)
        self._db.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS checks (
                ts REAL NOT NULL, kind TEXT NOT NULL,
                primary_mbps REAL, secondary_mbps REAL,
                gateway_ok INTEGER, verdict TEXT, detail TEXT);
            CREATE INDEX IF NOT EXISTS checks_ts ON checks(ts);
            CREATE TABLE IF NOT EXISTS events (
                ts REAL NOT NULL, kind TEXT NOT NULL, message TEXT);
            CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
            """
        )
        self._last_prune = 0.0

    def add_check(self, kind, primary=None, secondary=None, gateway_ok=None,
                  verdict="", detail="", ts=None):
        gw = None if gateway_ok is None else int(bool(gateway_ok))
        with self._lock:
            self._db.execute(
                "INSERT INTO checks VALUES (?,?,?,?,?,?,?)",
                (ts or time.time(), kind, primary, secondary, gw, verdict, detail),
            )
            self._db.commit()

    def add_event(self, kind: str, message: str):
        log.info("[%s] %s", kind, message)
        with self._lock:
            self._db.execute("INSERT INTO events VALUES (?,?,?)", (time.time(), kind, message))
            self._db.commit()

    def checks_since(self, since: float, limit: int = 20000) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, kind, primary_mbps, secondary_mbps, gateway_ok, verdict, detail "
                "FROM checks WHERE ts >= ? ORDER BY ts DESC LIMIT ?", (since, limit)
            ).fetchall()
        keys = ("ts", "kind", "primary", "secondary", "gateway_ok", "verdict", "detail")
        return [dict(zip(keys, r)) for r in reversed(rows)]

    def tests_since(self, since: float, limit: int = 20000) -> list[dict]:
        """Everything except quick-check failures (those are bucketed)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, kind, primary_mbps, secondary_mbps, gateway_ok, verdict, detail "
                "FROM checks WHERE ts >= ? AND kind != 'canary' ORDER BY ts DESC LIMIT ?",
                (since, limit),
            ).fetchall()
        keys = ("ts", "kind", "primary", "secondary", "gateway_ok", "verdict", "detail")
        return [dict(zip(keys, r)) for r in reversed(rows)]

    def canary_fail_buckets(self, since: float, bucket_s: float) -> list[dict]:
        bucket_s = max(bucket_s, 1.0)
        with self._lock:
            rows = self._db.execute(
                "SELECT CAST(ts / ? AS INTEGER) AS b, COUNT(*), MIN(primary_mbps), MIN(ts), MAX(ts) "
                "FROM checks WHERE ts >= ? AND kind = 'canary' GROUP BY b ORDER BY b",
                (bucket_s, since),
            ).fetchall()
        return [{"ts": (r[3] + r[4]) / 2, "count": r[1], "mbps": r[2], "first": r[3], "last": r[4]}
                for r in rows]

    def events(self, since: float = 0, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, kind, message FROM events WHERE ts >= ? ORDER BY ts DESC LIMIT ?",
                (since, limit),
            ).fetchall()
        return [{"ts": r[0], "kind": r[1], "message": r[2]} for r in rows]

    def count_events(self, kind: str, since: float) -> int:
        with self._lock:
            return self._db.execute(
                "SELECT COUNT(*) FROM events WHERE kind = ? AND ts >= ?", (kind, since)
            ).fetchone()[0]

    def prune(self, days: int):
        now = time.time()
        if now - self._last_prune < 3600:
            return
        self._last_prune = now
        cutoff = now - days * 86400
        with self._lock:
            self._db.execute("DELETE FROM checks WHERE ts < ?", (cutoff,))
            self._db.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
            self._db.commit()
