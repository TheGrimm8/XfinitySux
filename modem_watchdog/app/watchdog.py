"""The watchdog state machine.

Detection is tiered so it can react in well under 30 s without burning data:

  quick check (every ~5 s)   ~50 KB must arrive within ~3 s. A healthy line
                             does this in a fraction of a second; the
                             "0.01 Mbps" failure can't.
        │ N failures in a row
        ▼
  confirm                    LAN check, then a short full test against the
                             primary AND a second, independent provider.
        │ both slow
        ▼
  restart (if allowed by backoff) → wait for boot → wait for recovery → settle

A periodic full test (every ~10 min) catches partial slowdowns that still
pass the quick check, and feeds the same confirm step.
"""

from __future__ import annotations

import collections
import concurrent.futures
import logging
import queue
import threading
import time

import discord
import ha
from probe import ProbeResult, gateway_reachable, probe
from store import DATA_DIR, History, Settings, State

log = logging.getLogger("watchdog")

PHASE_LABELS = {
    "starting": "Starting",
    "healthy": "Healthy",
    "suspect": "Suspect",
    "confirming": "Confirming",
    "degraded": "Degraded",
    "lan_issue": "LAN issue",
    "backoff": "Backing off",
    "restarting": "Power cycling",
    "waiting_boot": "Modem booting",
    "waiting_recovery": "Waiting for internet",
    "settling": "Settling",
}

SWITCH_POLL_S = 15


class Watchdog:
    def __init__(self, settings: Settings, state: State, history: History):
        self.settings = settings
        self.state = state
        self.history = history

        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.RLock()

        self.phase = "starting"
        self.phase_detail = ""
        self.phase_since = time.time()
        self.phase_until: float | None = None

        self.canary_streak = 0
        self.full_bad = 0
        self.canary_log: collections.deque = collections.deque(maxlen=120)
        self.last_full: dict | None = None
        self.last_confirm: dict | None = None
        self._canary_idx = 0
        self._episode_logged = False
        self._confirm_quiet_until = 0.0
        # When the current problem was first seen (first failed check). Turns
        # into the start of an outage if the problem is confirmed.
        self._suspect_since: float | None = None

        self._next_full = 0.0
        self._next_canary = 0.0
        self._check_req = False
        self._restart_req: str | None = None
        self.cycling = False

        self.switch_state: str | None = None
        self._switch_polled = 0.0
        self._switch_off_since: float | None = None

        # HA publishing / notifications happen off the main loop so a slow or
        # restarting HA can never delay detection.
        self._bg: queue.Queue = queue.Queue(maxsize=100)
        threading.Thread(target=self._bg_worker, daemon=True, name="ha-bg").start()

        self.discord = discord.DiscordNotifier(
            DATA_DIR, self.settings.get,
            on_error=lambda msg: self.history.add_event("error", msg))

    # ------------------------------------------------------------------ API
    def stop(self):
        self._stop.set()
        self._wake.set()

    def request_check(self):
        self._check_req = True
        self._wake.set()

    def request_restart(self, reason: str) -> str | None:
        if not self.settings.get()["switch_entity"]:
            return "No modem switch configured"
        if self.cycling:
            return "A restart is already in progress"
        self._restart_req = reason
        self._wake.set()
        return None

    def set_auto_restart(self, enabled: bool):
        self.state.update(auto_restart=bool(enabled))
        self.history.add_event("config", f"Automatic restarts {'enabled' if enabled else 'disabled'}")
        self._publish()

    def settings_changed(self):
        # Re-evaluate soon with the new numbers.
        self._next_canary = 0
        self._wake.set()

    def status(self) -> dict:
        s = self.settings.get()
        st = self.state.get()
        now = time.time()
        n = st["consecutive_restarts"]
        cooldown = self._cooldown_s(s, n)
        next_allowed = st["last_restart_ts"] + cooldown if n else None
        canaries = list(self.canary_log)
        return {
            "now": now,
            "phase": self.phase,
            "phase_label": PHASE_LABELS.get(self.phase, self.phase),
            "phase_detail": self.phase_detail,
            "phase_since": self.phase_since,
            "phase_until": self.phase_until,
            "configured": bool(s["switch_entity"]),
            "ha_available": ha.available(),
            "auto_restart": st["auto_restart"],
            "cycling": self.cycling,
            "switch_entity": s["switch_entity"],
            "switch_state": self.switch_state,
            "threshold_mbps": s["threshold_mbps"],
            "last_full": self.last_full,
            "last_confirm": self.last_confirm,
            "canary_enabled": s["canary_enabled"],
            "canary_streak": self.canary_streak,
            "canary_required": s["canary_failures_required"],
            "canaries": canaries[-60:],
            "full_bad": self.full_bad,
            "full_bad_required": s["full_bad_required"],
            "next_full": self._next_full,
            "consecutive_restarts": n,
            "total_restarts": st["total_restarts"],
            "last_restart_ts": st["last_restart_ts"] or None,
            "next_restart_allowed": next_allowed if next_allowed and next_allowed > now else None,
            "restarts_24h": self.history.count_events("restart", now - 86400),
            "restarts_7d": self.history.count_events("restart", now - 7 * 86400),
            "data_gb_month": self.data_estimate_gb(s),
            "outage": self.state.get()["outage"],
            "discord_enabled": bool(s["discord_webhook_url"]),
            "discord_pending": self.discord.pending(),
            "discord_last_error": self.discord.last_error,
            "worst_case_detect_s": self.worst_case_detect_s(s),
        }

    @staticmethod
    def data_estimate_gb(s: dict) -> float:
        per_day = s["full_bytes"] * (1440 / s["full_interval_min"])
        if s["canary_enabled"]:
            per_day += s["canary_bytes"] * (86400 / s["canary_interval_s"])
        return round(per_day * 30 / 1e9, 1)

    @staticmethod
    def worst_case_detect_s(s: dict) -> float | None:
        if not s["canary_enabled"]:
            return None
        # Failure starts right after a passing quick check: wait one interval,
        # that check times out, further checks follow 1 s apart, then the LAN
        # check (worst ~2 s) and the parallel confirmation tests.
        n = s["canary_failures_required"]
        return round(
            s["canary_interval_s"] + s["canary_timeout_s"]
            + (n - 1) * (1 + s["canary_timeout_s"])
            + 2 + s["confirm_timeout_s"],
            0,
        )

    # ------------------------------------------------------------- main loop
    def run(self):
        self._startup_recovery()
        now = time.time()
        self._next_canary = now + 2
        self._next_full = now + 5
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:  # noqa: BLE001 - never let the loop die
                log.exception("Watchdog tick failed")
                self._stop.wait(5)
            now = time.time()
            s = self.settings.get()
            due = min(self._next_full, self._next_canary if s["canary_enabled"] else now + 5)
            self._wake.wait(max(0.2, min(due - now, 5)))
            self._wake.clear()

    def _tick(self):
        s = self.settings.get()
        self.history.prune(s["history_days"])

        if self._restart_req:
            reason, self._restart_req = self._restart_req, None
            self._cycle(s, reason, manual=True)
            return

        self._failsafe(s)
        now = time.time()

        if self._check_req or now >= self._next_full:
            self._check_req = False
            delay = self._full_check(s)
            self._next_full = time.time() + delay
            self._next_canary = time.time() + s["canary_interval_s"]
            return

        if s["canary_enabled"] and now >= self._next_canary:
            delay = self._canary(s)
            self._next_canary = time.time() + delay

    # --------------------------------------------------------------- checks
    def _canary(self, s: dict) -> float:
        """Run one quick check. Returns seconds until the next one."""
        urls = [s["primary_url"], s["secondary_url"]]
        url = urls[self._canary_idx % 2] or s["primary_url"]
        self._canary_idx += 1
        r = probe(url, s["canary_bytes"], s["canary_timeout_s"])
        ts = time.time()

        if r.inconclusive:
            # Server answered quickly with an error (e.g. rate limit): the link
            # moves data, we just can't measure. Not a failure.
            self.canary_log.append({"ts": ts, "result": "inconclusive", "ms": None})
            return s["canary_interval_s"]

        if r.complete:
            self.canary_log.append({"ts": ts, "result": "ok", "ms": round(r.elapsed * 1000)})
            if self.canary_streak:
                log.info("Quick check passing again")
            self.canary_streak = 0
            if self.full_bad == 0 and not self.state.get()["outage"]:
                self._suspect_since = None
            if self.state.get()["outage"] or self.phase in ("backoff", "degraded", "lan_issue"):
                # Looks better: confirm with a real test right away. That test
                # is what closes the outage and sends "internet is back".
                self._check_req = True
            elif self.phase == "suspect" and self.full_bad == 0:
                self._set_phase("healthy")
            return s["canary_interval_s"]

        self.canary_log.append({"ts": ts, "result": "fail", "ms": None})
        self.canary_streak += 1
        if self._suspect_since is None:
            self._suspect_since = ts - r.elapsed
        self.history.add_check(
            "canary", primary=r.mbps, verdict="fail",
            detail=f"{r.bytes} B in {r.elapsed:.1f}s from {_host(url)}"
            + (f" ({r.error})" if r.error and r.error != "timeout" else ""),
        )

        if self.phase in ("backoff", "degraded") or time.time() < self._confirm_quiet_until:
            # Already known-bad (or just confirmed fine); don't hammer the
            # confirm step every few seconds.
            return s["canary_interval_s"]

        if self.canary_streak < s["canary_failures_required"]:
            self._set_phase(
                "suspect",
                f"Quick check failed ({self.canary_streak}/{s['canary_failures_required']}): "
                f"{r.bytes // 1000} KB in {r.elapsed:.1f}s",
            )
            return 1.0  # re-check almost immediately: this is the fast path

        self._confirm(s, trigger=f"{self.canary_streak} quick checks failed")
        return s["canary_interval_s"]

    def _full_check(self, s: dict) -> float:
        """Periodic (or on-demand) full test. Returns seconds until the next."""
        interval = s["full_interval_min"] * 60
        gw = gateway_reachable(s["gateway_ip"])
        r = probe(s["primary_url"], s["full_bytes"], s["full_timeout_s"])
        self.last_full = {"ts": time.time(), **r.as_dict(), "gateway_ok": gw}

        if gw is False:
            self.history.add_check("full", r.mbps, None, gw, "lan", "Gateway unreachable")
            self._set_phase("lan_issue", f"Can't reach router at {s['gateway_ip']}")
            return 60
        if r.inconclusive:
            self.history.add_check("full", None, None, gw, "inconclusive", r.error or "")
            return interval

        if r.ok(s["threshold_mbps"]):
            self.history.add_check("full", r.mbps, None, gw, "ok")
            self._healthy(f"{_fmt(r.mbps)} Mbit/s", mbps=r.mbps)
            self._publish()
            return interval

        self.full_bad += 1
        if self._suspect_since is None:
            self._suspect_since = time.time() - r.elapsed
        self.history.add_check("full", r.mbps, None, gw, "slow",
                               f"{self.full_bad}/{s['full_bad_required']}")
        self._publish()
        if self.phase in ("backoff", "degraded"):
            self._degraded(s, "still slow")
            return min(interval, 120)
        if self.full_bad < s["full_bad_required"]:
            self._set_phase("suspect",
                            f"Full test slow ({self.full_bad}/{s['full_bad_required']}): {_fmt(r.mbps)} Mbit/s")
            return min(interval, 60)  # re-test soon instead of waiting the full interval
        self._confirm(s, trigger=f"{self.full_bad} slow full tests", primary=r)
        return min(interval, 120) if self.phase in ("backoff", "degraded") else interval

    def _confirm(self, s: dict, trigger: str, primary: ProbeResult | None = None):
        self._set_phase("confirming", trigger)
        thr = s["threshold_mbps"]

        gw = gateway_reachable(s["gateway_ip"])
        if gw is False:
            self.history.add_check("confirm", None, None, gw, "lan", trigger)
            self._set_phase("lan_issue", f"Can't reach router at {s['gateway_ip']}")
            return

        # Both providers in parallel: halves the time to a decision. Sharing
        # the line costs nothing meaningful (each still gets far more than
        # the threshold on a healthy connection).
        with concurrent.futures.ThreadPoolExecutor(2) as ex:
            f_sec = ex.submit(probe, s["secondary_url"], s["full_bytes"], s["confirm_timeout_s"])
            f_pri = None if primary else ex.submit(
                probe, s["primary_url"], s["full_bytes"], s["confirm_timeout_s"])
            secondary = f_sec.result()
            primary = primary or f_pri.result()

        if primary.ok(thr):
            self.history.add_check("confirm", primary.mbps, secondary.mbps, gw, "false_alarm", trigger)
            self.history.add_event(
                "info", f"{trigger}, but full test was fine ({_fmt(primary.mbps)} Mbit/s). Ignoring.")
            self._confirm_quiet_until = time.time() + 120
            self._healthy("false alarm", mbps=primary.mbps)
            return
        self.last_confirm = {"ts": time.time(), "primary": primary.as_dict(),
                             "secondary": secondary.as_dict(), "trigger": trigger}

        if secondary.ok(thr):
            self.history.add_check("confirm", primary.mbps, secondary.mbps, gw, "primary_only", trigger)
            self.history.add_event(
                "info",
                f"{trigger}; primary slow but {_host(s['secondary_url'])} fine "
                f"({_fmt(secondary.mbps)} Mbit/s). Provider issue, not restarting.")
            self._confirm_quiet_until = time.time() + 120
            self._healthy("primary test provider issue", mbps=secondary.mbps)
            return
        if primary.inconclusive and secondary.inconclusive:
            self.history.add_check("confirm", None, None, gw, "inconclusive", trigger)
            self._set_phase("suspect", "Both test servers returned errors; can't confirm")
            return

        self.history.add_check("confirm", primary.mbps, secondary.mbps, gw, "confirmed", trigger)
        self._degraded(
            s,
            f"{trigger}; confirmed: {_fmt(primary.mbps)} / {_fmt(secondary.mbps)} Mbit/s",
        )

    def _healthy(self, detail: str = "", mbps: float | None = None):
        self.full_bad = 0
        self.canary_streak = 0
        self._episode_logged = False
        self._suspect_since = None
        s = self.settings.get()
        st = self.state.get()
        if st["outage"]:
            self._finish_outage(mbps, via_restart=False)
        elif self.phase == "lan_issue":
            self.history.add_event("info", f"Router reachable again ({detail}).")
        # Only forgive past restarts once the line has *stayed* healthy for a
        # while. Otherwise a link that flaps (fine for a minute after each
        # restart, then broken again) would be restarted every few minutes.
        stable_for = time.time() - st["last_restart_ts"]
        if st["consecutive_restarts"] > 0 and stable_for >= s["stable_reset_min"] * 60:
            self.state.update(consecutive_restarts=0)
            self.history.add_event(
                "info", f"Stable for {int(stable_for // 60)} min since the last restart; backoff reset.")
        self._set_phase("healthy", detail)

    def _degraded(self, s: dict, reason: str):
        self._start_outage(reason)
        st = self.state.get()
        if not st["auto_restart"] or not s["switch_entity"]:
            why = "automatic restarts are off" if s["switch_entity"] else "no modem switch configured"
            self._set_phase("degraded", f"{reason} (not restarting: {why})")
            if not self._episode_logged:
                self._episode_logged = True
                self.history.add_event("degraded", f"{reason}. Not restarting: {why}.")
                self._notify("Internet degraded", f"{reason}. Not restarting: {why}.")
            return

        n = st["consecutive_restarts"]
        allowed_at = st["last_restart_ts"] + self._cooldown_s(s, n)
        if n and time.time() < allowed_at:
            self._set_phase(
                "backoff",
                f"Still degraded after {n} restart{'s' if n != 1 else ''}; "
                f"next attempt allowed at {time.strftime('%H:%M', time.localtime(allowed_at))}",
                until=allowed_at,
            )
            if not self._episode_logged:
                self._episode_logged = True
                self.history.add_event("backoff", self.phase_detail)
            return

        self._cycle(s, reason)

    @staticmethod
    def _cooldown_s(s: dict, n: int) -> float:
        if n <= 0:
            return 0
        return min(s["backoff_base_min"] * 2 ** (n - 1), s["backoff_max_min"]) * 60

    # --------------------------------------------------------------- restart
    def _cycle(self, s: dict, reason: str, manual: bool = False):
        entity = s["switch_entity"]
        if not entity or self.cycling:
            return
        try:
            cur = ha.get_state(entity)
        except ha.HAError as e:
            cur = None
            log.warning("Could not read %s: %s", entity, e)
        if not cur or cur.get("state") in ("unavailable", "unknown"):
            msg = f"Wanted to restart the modem ({reason}) but {entity} is unavailable."
            self.history.add_event("error", msg)
            self._notify("Cannot restart modem", msg)
            self._discord("problem", "⚠️ Can't restart the modem", msg, discord.RED, ping=True)
            self._set_phase("degraded", msg)
            return

        self.cycling = True
        self._start_outage(reason, manual=manual)
        o = self.state.get()["outage"]
        self.state.update(outage={**o, "restarts": o["restarts"] + [time.time()]})
        st = self.state.update(
            cycle_in_progress=True,
            last_restart_ts=time.time(),
            consecutive_restarts=self.state.get()["consecutive_restarts"] + (0 if manual else 1),
            total_restarts=self.state.get()["total_restarts"] + 1,
        )
        attempt = "" if manual else f" (attempt {st['consecutive_restarts']} since last healthy)"
        self.history.add_event("restart", f"{'Manual restart' if manual else 'Restarting modem'}: {reason}{attempt}")
        self._notify("Restarting modem", f"{reason}{attempt}")
        self._discord("restart", "🔄 Restarting modem", f"{reason}{attempt}", discord.BLUE)
        recovered = False
        powered_on = False
        try:
            self._set_phase("restarting", f"Power off for {s['off_seconds']}s", until=time.time() + s["off_seconds"])
            if not self._switch(entity, False, retries=3):
                powered_on = True  # never went off
                self._set_phase("degraded", f"Could not turn off {entity}")
                return
            self._sleep(s["off_seconds"])
            self._set_phase("restarting", "Powering on")
            # Turning it back ON is the one thing that must not fail. This
            # also runs when the add-on is stopping (the first attempt is
            # made before checking the stop flag).
            powered_on = self._switch(entity, True, retries=40, wait=10)

            self._set_phase("waiting_boot", "Modem is booting and registering",
                            until=time.time() + s["boot_wait_s"])
            self._sleep(s["boot_wait_s"])

            deadline = time.time() + s["recovery_timeout_min"] * 60
            self._set_phase("waiting_recovery", "Testing until throughput is back", until=deadline)
            while not self._stop.is_set() and time.time() < deadline:
                r = probe(s["primary_url"], s["full_bytes"], s["confirm_timeout_s"])
                ok = r.ok(s["threshold_mbps"])
                self.history.add_check("recovery", r.mbps, None, None, "ok" if ok else "slow")
                if ok:
                    recovered = True
                    self.last_full = {"ts": time.time(), **r.as_dict(), "gateway_ok": None}
                    break
                self._sleep(15)

            if s["settle_s"]:
                self._set_phase("settling", "Letting the connection settle",
                                until=time.time() + s["settle_s"])
                self._sleep(s["settle_s"])
        finally:
            self.cycling = False
            # If we never confirmed power-on, leave the flag set so the next
            # start of the add-on turns the modem back on.
            self.state.update(cycle_in_progress=not powered_on)
            self.full_bad = 0
            self.canary_streak = 0
            self._episode_logged = False
            self._next_full = time.time() + 5   # verify right away
            self._next_canary = time.time() + s["canary_interval_s"]

        if self._stop.is_set() or not powered_on:
            return
        if recovered:
            self._suspect_since = None
            self._finish_outage(self.last_full["mbps"], via_restart=True)
            self._set_phase("healthy", "Recovered after restart")
        else:
            msg = ("Modem restarted but throughput is still low. Will retry with backoff; "
                   "this may be an ISP outage.")
            self.history.add_event("restart_failed", msg)
            self._notify("Still degraded after restart", msg)
            self._discord("problem", "⚠️ Restart didn't fix it", msg, discord.YELLOW)
            self._set_phase("degraded", msg)

    def _switch(self, entity: str, on: bool, retries: int, wait: float = 5) -> bool:
        svc = "turn_on" if on else "turn_off"
        for i in range(retries):
            try:
                ha.call_service("switch", svc, {"entity_id": entity})
                self.switch_state = "on" if on else "off"
                return True
            except ha.HAError as e:
                log.warning("%s %s failed (%d/%d): %s", svc, entity, i + 1, retries, e)
                if self._stop.wait(wait):
                    break
        self.history.add_event("error", f"Could not {svc.replace('_', ' ')} {entity}")
        if on:
            self._notify("Modem may be OFF", f"Failed to turn {entity} back on. Check it now.")
            self._discord("problem", "🚨 Modem may be OFF",
                          f"Failed to turn `{entity}` back on. Check it now.", discord.RED, ping=True)
        return False

    def _sleep(self, seconds: float):
        self._stop.wait(seconds)

    # ------------------------------------------------------------ failsafes
    def _startup_recovery(self):
        st = self.state.get()
        s = self.settings.get()
        self.history.add_event("start", "Watchdog started")
        if st["cycle_in_progress"] and s["switch_entity"]:
            self.history.add_event("failsafe", "Add-on restarted mid power cycle; making sure the modem is on")
            if self._switch(s["switch_entity"], True, retries=60, wait=10):
                self.state.update(cycle_in_progress=False)

    def _failsafe(self, s: dict):
        entity = s["switch_entity"]
        now = time.time()
        if not entity or now - self._switch_polled < SWITCH_POLL_S:
            return
        self._switch_polled = now
        try:
            cur = ha.get_state(entity)
            self.switch_state = cur.get("state") if cur else "missing"
        except ha.HAError:
            self.switch_state = "unknown"
            return
        if self.switch_state != "off" or self.cycling:
            self._switch_off_since = None
            return
        self._switch_off_since = self._switch_off_since or now
        if s["failsafe_keep_on"] and now - self._switch_off_since >= s["failsafe_off_s"]:
            self.history.add_event(
                "failsafe", f"{entity} was off for {int(now - self._switch_off_since)}s; turning it back on")
            self._notify("Modem was off", f"{entity} was off outside a restart; turned it back on.")
            self._discord("problem", "⚠️ Modem was switched off",
                          f"`{entity}` was off outside a restart; turned it back on.", discord.YELLOW)
            self._switch(entity, True, retries=3)
            self._switch_off_since = None

    # ---------------------------------------------------------------- outages
    def _start_outage(self, reason: str, manual: bool = False):
        """Open an outage record (persisted, so it survives add-on restarts)."""
        if self.state.get()["outage"]:
            return
        now = time.time()
        start = now if manual else (self._suspect_since or now)
        self.state.update(outage={
            "start": start, "confirmed": now, "restarts": [],
            "manual": manual, "reason": reason,
        })

    def _finish_outage(self, mbps: float | None, via_restart: bool):
        o = self.state.get()["outage"]
        if not o:
            return
        now = time.time()
        self.state.update(outage=None)
        dur = now - o["start"]
        restarts = o["restarts"]
        n = len(restarts)
        dur_txt = discord.fmt_duration(dur)

        if o["manual"] and n <= 1:
            how = "Manual restart"
        elif via_restart:
            how = "Modem restart" if n == 1 else f"Modem restart (attempt {n})"
        elif n:
            how = f"On its own, after {n} restart{'s' if n > 1 else ''} didn't help"
        else:
            how = "On its own (no restart)"

        # Event log / HA notification: plain local times.
        hm = lambda t: time.strftime("%H:%M:%S", time.localtime(t))  # noqa: E731
        summary = (f"Internet back after {dur_txt} (down {hm(o['start'])} → {hm(now)}). "
                   f"Recovered by: {how.lower()}."
                   + (f" Throughput now {_fmt(mbps)} Mbit/s." if mbps is not None else ""))
        self.history.add_event("restart_ok" if via_restart else "recovered", summary)
        self._notify("Internet is back", summary)

        # Discord: <t:…> timestamps render in each reader's own timezone.
        t = lambda ts, f="T": f"<t:{int(ts)}:{f}>"  # noqa: E731
        fields = [("Recovered by", how)]
        if n:
            fields.append(("Modem restarts", t(restarts[0]) if n == 1
                           else f"{n} (first {t(restarts[0])}, last {t(restarts[-1])})"))
        if not o["manual"]:
            fields.append(("Detected after", discord.fmt_duration(o["confirmed"] - o["start"])))
        if mbps is not None:
            fields.append(("Throughput now", f"{_fmt(mbps)} Mbit/s"))
        span_fmt = "f" if dur > 12 * 3600 else "T"
        self._discord(
            "recovery",
            "✅ Back online after manual restart" if o["manual"] and n <= 1 else "✅ Internet is back",
            f"Down for **{dur_txt}**  ({t(o['start'], span_fmt)} → {t(now, span_fmt)})",
            discord.GREEN, fields=fields, ping=True,
        )
        self.discord.wake()  # internet is up: flush anything queued now

    def _discord(self, kind: str, title: str, description: str, color: int,
                 fields: list | None = None, ping: bool = False):
        s = self.settings.get()
        enabled = {"recovery": s["discord_on_recovery"], "restart": s["discord_on_restart"],
                   "problem": s["discord_on_problems"]}.get(kind, False)
        if enabled:
            self.discord.send(title, description, color, fields=fields, ping=ping)

    # ----------------------------------------------------- phase + publish
    def _set_phase(self, phase: str, detail: str = "", until: float | None = None):
        changed = phase != self.phase
        if changed:
            self.phase_since = time.time()
            log.info("Phase: %s%s", phase, f" — {detail}" if detail else "")
        self.phase, self.phase_detail, self.phase_until = phase, detail, until
        if changed:
            self._publish()

    def _publish(self):
        s = self.settings.get()
        st = self.state.get()
        mbps = self.last_full.get("mbps") if self.last_full else None
        items = [
            ("sensor.modem_watchdog_throughput", mbps if mbps is not None else "unknown", {
                "friendly_name": "Modem watchdog throughput",
                "unit_of_measurement": "Mbit/s",
                "device_class": "data_rate",
                "state_class": "measurement",
                "icon": "mdi:speedometer",
            }),
            ("sensor.modem_watchdog_status", PHASE_LABELS.get(self.phase, self.phase), {
                "friendly_name": "Modem watchdog status",
                "icon": "mdi:router-network",
                "detail": self.phase_detail,
                "auto_restart": st["auto_restart"],
                "consecutive_restarts": st["consecutive_restarts"],
                "total_restarts": st["total_restarts"],
                "last_restart": _iso(st["last_restart_ts"]),
                "switch": s["switch_entity"],
            }),
        ]
        self._enqueue(("states", items))

    def _notify(self, title: str, message: str):
        self._enqueue(("notify", title, message))

    def _enqueue(self, item):
        try:
            self._bg.put_nowait(item)
        except queue.Full:
            pass

    def _bg_worker(self):
        while True:
            item = self._bg.get()
            if not ha.available():
                continue
            try:
                if item[0] == "states":
                    for eid, state, attrs in item[1]:
                        ha.set_state(eid, state, attrs)
                elif item[0] == "notify":
                    _, title, message = item
                    s = self.settings.get()
                    stamp = time.strftime("%b %d %H:%M")
                    if s["notify_persistent"]:
                        ha.call_service("persistent_notification", "create", {
                            "notification_id": "modem_watchdog",
                            "title": f"Modem watchdog: {title}",
                            "message": f"{stamp} — {message}",
                        })
                    if s["notify_service"]:
                        svc = s["notify_service"].removeprefix("notify.")
                        ha.call_service("notify", svc, {"title": f"Modem: {title}", "message": message})
                    ha.call_service("logbook", "log", {"name": "Modem watchdog", "message": f"{title}: {message}"})
            except ha.HAError as e:
                log.debug("HA call failed: %s", e)


def _host(url: str) -> str:
    try:
        return url.split("/")[2]
    except IndexError:
        return url


def _fmt(v) -> str:
    if v is None:
        return "—"
    if v < 0.01:
        return "<0.01"
    if v < 1:
        return f"{v:.2f}"
    if v < 10:
        return f"{v:.1f}"
    return f"{v:,.0f}"


def _iso(ts: float) -> str | None:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts)) if ts else None
