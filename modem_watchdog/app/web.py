"""HTTP server for the ingress panel and its JSON API."""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import discord
import ha
from store import schema_for_ui

log = logging.getLogger("web")

STATIC = os.path.join(os.path.dirname(__file__), "static")
# The Supervisor's ingress proxy. Anything else is refused, so the panel is
# only reachable through HA's authenticated UI.
INGRESS_IPS = {"172.30.32.2", "127.0.0.1", "::1"}
ALLOW_ANY = os.environ.get("ALLOW_ANY_CLIENT") == "1"


def make_server(wd, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "ModemWatchdog"

        def log_message(self, fmt, *args):
            log.debug("%s " + fmt, self.client_address[0], *args)

        # ---------------------------------------------------------- helpers
        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200):
            self._send(code, json.dumps(obj).encode(), "application/json")

        def _allowed(self, path: str) -> bool:
            if ALLOW_ANY or path == "/api/health":
                return True
            return self.client_address[0] in INGRESS_IPS

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if not n:
                return {}
            return json.loads(self.rfile.read(min(n, 65536)))

        # ------------------------------------------------------------- GET
        def do_GET(self):
            u = urlparse(self.path)
            path, q = u.path, parse_qs(u.query)
            if not self._allowed(path):
                return self._send(403, b"Forbidden", "text/plain")

            if path == "/api/health":
                return self._json({"ok": True})
            if path == "/api/status":
                return self._json(wd.status())
            if path == "/api/history":
                hours = float(q.get("hours", ["24"])[0])
                since = time.time() - hours * 3600
                return self._json({
                    "since": since,
                    "tests": wd.history.tests_since(since),
                    # ~1 bucket per 3 px of a wide chart
                    "canary_fails": wd.history.canary_fail_buckets(since, hours * 3600 / 400),
                    "events": wd.history.events(since, limit=1000),
                })
            if path == "/api/events":
                return self._json(wd.history.events(limit=int(q.get("limit", ["200"])[0])))
            if path == "/api/settings":
                return self._json({"values": wd.settings.get(), "schema": schema_for_ui()})
            if path == "/api/switches":
                try:
                    return self._json(ha.list_switches())
                except ha.HAError as e:
                    return self._json({"error": str(e)}, 502)

            # Static files
            rel = "index.html" if path in ("", "/") else path.lstrip("/")
            full = os.path.normpath(os.path.join(STATIC, rel.removeprefix("static/")))
            if not full.startswith(STATIC) or not os.path.isfile(full):
                return self._send(404, b"Not found", "text/plain")
            with open(full, "rb") as f:
                ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
                return self._send(200, f.read(), ctype)

        # ------------------------------------------------------------ POST
        def do_POST(self):
            path = urlparse(self.path).path
            if not self._allowed(path):
                return self._send(403, b"Forbidden", "text/plain")
            try:
                body = self._body()
            except ValueError:
                return self._json({"error": "Invalid JSON"}, 400)

            if path == "/api/check":
                wd.request_check()
                return self._json({"ok": True})
            if path == "/api/restart":
                err = wd.request_restart(body.get("reason") or "Manual restart from panel")
                return self._json({"error": err}, 409) if err else self._json({"ok": True})
            if path == "/api/auto":
                wd.set_auto_restart(bool(body.get("enabled")))
                return self._json({"ok": True})
            if path == "/api/discord/test":
                # Uses the URL typed in the form, so it can be tested before saving.
                url = (body.get("url") or "").strip() or wd.settings.get()["discord_webhook_url"]
                if not url:
                    return self._json({"error": "Enter a webhook URL first"}, 400)
                if not discord.valid_webhook(url):
                    return self._json({"error": "That doesn't look like a Discord webhook URL"}, 400)
                try:
                    wd.discord.send_test(url, body.get("mention") or "")
                except discord.DiscordError as e:
                    return self._json({"error": str(e)}, 502)
                return self._json({"ok": True})
            if path == "/api/settings":
                try:
                    values = wd.settings.validate_and_update(body)
                except (ValueError, TypeError) as e:
                    return self._json({"error": str(e)}, 400)
                wd.history.add_event("config", "Settings updated")
                wd.settings_changed()
                return self._json({"values": values})
            return self._json({"error": "Not found"}, 404)

    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    srv.daemon_threads = True
    return srv
