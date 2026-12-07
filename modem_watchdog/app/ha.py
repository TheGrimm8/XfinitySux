"""Tiny Home Assistant REST client (via the Supervisor proxy)."""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request

log = logging.getLogger("ha")

# Inside an add-on with `homeassistant_api: true` this proxy needs only the
# SUPERVISOR_TOKEN that the Supervisor injects. HA_URL/HA_TOKEN allow running
# the app outside HA for development.
BASE = os.environ.get("HA_URL", "http://supervisor/core/api").rstrip("/")
TOKEN = os.environ.get("HA_TOKEN") or os.environ.get("SUPERVISOR_TOKEN", "")

# Local LAN traffic only: never route these through an env-configured proxy.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class HAError(Exception):
    pass


def _request(method: str, path: str, body: dict | None = None, timeout: float = 10):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json",
        },
    )
    try:
        with _opener.open(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise HAError(f"{method} {path}: HTTP {e.code}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise HAError(f"{method} {path}: {e}") from e


def available() -> bool:
    return bool(TOKEN)


def get_state(entity_id: str) -> dict | None:
    return _request("GET", f"/states/{entity_id}")


def call_service(domain: str, service: str, data: dict, timeout: float = 15) -> None:
    _request("POST", f"/services/{domain}/{service}", data, timeout=timeout)


def set_state(entity_id: str, state, attributes: dict) -> None:
    _request("POST", f"/states/{entity_id}", {"state": state, "attributes": attributes}, timeout=5)


def list_switches() -> list[dict]:
    """Entities that can power a modem: switch.* and light.*/input_boolean are
    excluded on purpose; smart plugs show up as switch.* in HA."""
    states = _request("GET", "/states") or []
    out = []
    for s in states:
        eid = s.get("entity_id", "")
        if eid.startswith("switch."):
            out.append(
                {
                    "entity_id": eid,
                    "name": s.get("attributes", {}).get("friendly_name", eid),
                    "state": s.get("state"),
                }
            )
    return sorted(out, key=lambda x: x["name"].lower())
