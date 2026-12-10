"""Discord webhook notifications with a persistent retry queue.

Most of what this add-on reports happens while the internet is down, when
Discord is unreachable. So messages go into a queue saved in /data and are
retried until Discord accepts them; nothing is lost if the add-on restarts.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("discord")

USER_AGENT = "DiscordBot (https://github.com/TheGrimm8/XfinitySux, 1.1)"
WEBHOOK_RE = re.compile(
    r"^https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api/(?:v\d+/)?webhooks/\d+/[\w-]+$"
)
MAX_QUEUE = 50
MAX_AGE_S = 48 * 3600

GREEN, YELLOW, RED, BLUE = 0x0AAC23, 0xFBB315, 0xDC3C3D, 0x257DE0


class DiscordError(Exception):
    pass


def valid_webhook(url: str) -> bool:
    if os.environ.get("DISCORD_ALLOW_ANY_URL") == "1":  # local testing only
        return url.startswith(("http://", "https://"))
    return bool(WEBHOOK_RE.match(url))


def mask(url: str) -> str:
    """Webhook URLs are secrets: never log the token part."""
    return re.sub(r"(/webhooks/\d+/).+$", r"\1…", url)


def mention_text(mention: str) -> str:
    """Accept a bare user ID, a role as 'role:ID', or a ready-made <@…>."""
    m = mention.strip()
    if not m:
        return ""
    if m.isdigit():
        return f"<@{m}>"
    if m.lower().startswith("role:") and m[5:].strip().isdigit():
        return f"<@&{m[5:].strip()}>"
    return m


def post(url: str, payload: dict, timeout: float = 10) -> None:
    """Send one message. Raises DiscordError(retry_after=…) on failure."""
    req = urllib.request.Request(
        url + ("&" if "?" in url else "?") + "wait=true",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
    except urllib.error.HTTPError as e:
        body = e.read(500).decode(errors="replace")
        err = DiscordError(f"Discord returned HTTP {e.code}: {body[:200]}")
        err.status = e.code
        err.retry_after = None
        if e.code == 429:
            try:
                err.retry_after = float(json.loads(body).get("retry_after", 5))
            except ValueError:
                err.retry_after = 5.0
        raise err from e
    except (urllib.error.URLError, OSError) as e:
        err = DiscordError(f"Could not reach Discord: {getattr(e, 'reason', e)}")
        err.status = None
        err.retry_after = None
        raise err from e


class DiscordNotifier:
    def __init__(self, data_dir: str, get_settings, on_error=None):
        self.path = os.path.join(data_dir, "discord_queue.json")
        self.get_settings = get_settings
        self.on_error = on_error or (lambda msg: None)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._queue: list[dict] = self._load()
        self.last_error: str | None = None
        self.last_sent: float | None = None
        threading.Thread(target=self._worker, daemon=True, name="discord").start()

    # ----------------------------------------------------------- queue file
    def _load(self) -> list[dict]:
        try:
            with open(self.path) as f:
                q = json.load(f)
            return q if isinstance(q, list) else []
        except (OSError, ValueError):
            return []

    def _save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self._queue, f)
        os.replace(tmp, self.path)

    def pending(self) -> int:
        with self._lock:
            return len(self._queue)

    # ----------------------------------------------------------------- API
    def send(self, title: str, description: str, color: int = BLUE,
             fields: list[tuple[str, str]] | None = None, ping: bool = False,
             ts: float | None = None) -> None:
        """Queue a message. Silently does nothing if no webhook is set."""
        s = self.get_settings()
        if not s.get("discord_webhook_url"):
            return
        ts = ts or time.time()
        embed = {
            "title": title[:256],
            "description": description[:4000],
            "color": color,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
            "footer": {"text": "Modem Watchdog"},
        }
        if fields:
            embed["fields"] = [{"name": n[:256], "value": v[:1024], "inline": True} for n, v in fields]
        msg = {"created": ts, "embed": embed, "ping": ping}
        with self._lock:
            self._queue.append(msg)
            del self._queue[:-MAX_QUEUE]
            self._save()
        self._wake.set()

    def send_test(self, url: str, mention: str = "") -> None:
        """Synchronous, so the panel can show the result right away."""
        content = mention_text(mention)
        post(url, {
            "username": "Modem Watchdog",
            "content": f"{content} Test message".strip(),
            "allowed_mentions": {"parse": ["users", "roles"]},
            "embeds": [{
                "title": "✅ Discord notifications are working",
                "description": "You'll get a message here when your internet comes back "
                               "after an outage, with how long it was down.",
                "color": GREEN,
                "footer": {"text": "Modem Watchdog"},
            }],
        })

    def wake(self) -> None:
        """Call when the internet is known to be back: retry immediately."""
        self._wake.set()

    # --------------------------------------------------------------- worker
    def _worker(self) -> None:
        delay = 0.0
        while True:
            # Nothing queued: sleep until send()/wake(). Otherwise wait out
            # the current retry delay (wake() cuts it short).
            self._wake.wait(timeout=max(delay, 0.5) if self._queue else None)
            self._wake.clear()
            s = self.get_settings()
            url = s.get("discord_webhook_url", "")
            with self._lock:
                now = time.time()
                before = len(self._queue)
                self._queue = [m for m in self._queue if now - m["created"] < MAX_AGE_S]
                if len(self._queue) != before:
                    self._save()
                head = self._queue[0] if self._queue else None
            if head is None:
                delay = 0.0
                continue
            if not url:  # webhook removed in settings: nothing to deliver to
                with self._lock:
                    self._queue.clear()
                    self._save()
                continue

            content = mention_text(s.get("discord_mention", "")) if head.get("ping") else ""
            embed = dict(head["embed"])
            late = time.time() - head["created"]
            if late > 120:
                # Sent while the internet was down: say so.
                embed["footer"] = {"text": f"Modem Watchdog · delayed {_fmt_dur(late)} (sent once online)"}
            payload = {
                "username": "Modem Watchdog",
                "embeds": [embed],
                "allowed_mentions": {"parse": ["users", "roles"]},
            }
            if content:
                payload["content"] = content

            try:
                post(url, payload)
            except DiscordError as e:
                self.last_error = str(e)
                if e.retry_after is not None:                 # rate limited
                    delay = e.retry_after + 0.5
                elif e.status in (400, 401, 403, 404):        # bad webhook/payload
                    log.warning("Dropping Discord message (%s) for %s", e, mask(url))
                    self.on_error(f"Discord rejected a message: {e}. Check the webhook URL.")
                    with self._lock:
                        if self._queue and self._queue[0] is head:
                            self._queue.pop(0)
                            self._save()
                    delay = 1.0
                else:                                          # offline / 5xx
                    delay = min(max(delay * 2, 15.0), 300.0)
                    log.debug("Discord unreachable, retrying in %.0fs: %s", delay, e)
                continue

            self.last_error = None
            self.last_sent = time.time()
            with self._lock:
                if self._queue and self._queue[0] is head:
                    self._queue.pop(0)
                    self._save()
            delay = 1.0  # small gap between messages; Discord allows ~5/2s


def _fmt_dur(sec: float) -> str:
    sec = int(round(sec))
    if sec < 60:
        return f"{sec} s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m} min {s} s" if s else f"{m} min"
    h, m = divmod(m, 60)
    return f"{h} h {m} min" if m else f"{h} h"


fmt_duration = _fmt_dur
