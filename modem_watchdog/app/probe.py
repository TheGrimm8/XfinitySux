"""Network probes: timed downloads and a gateway reachability check.

Ping can't see the failure this add-on exists for (link up, throughput ~0),
so every probe moves real bytes and measures how fast they arrive.
"""

from __future__ import annotations

import re
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, asdict

USER_AGENT = "ha-modem-watchdog/1.0"


@dataclass
class ProbeResult:
    url: str
    bytes: int
    elapsed: float          # seconds, capped at the probe's time limit
    http: int | None        # HTTP status, None if we never got a response
    error: str | None
    complete: bool          # received every byte we asked for
    inconclusive: bool      # server answered with an error status: link works,
                            # but we couldn't measure throughput
    mbps: float | None      # None when inconclusive

    def ok(self, threshold_mbps: float) -> bool:
        return self.mbps is not None and self.mbps >= threshold_mbps

    def as_dict(self) -> dict:
        return asdict(self)


def _sized_url(url: str, nbytes: int) -> str:
    """Cloudflare's endpoint takes the size as a query param; ask for exactly
    what we'll read so we don't pull extra bytes over the wire."""
    if "speed.cloudflare.com/__down" in url:
        if re.search(r"bytes=\d+", url):
            return re.sub(r"bytes=\d+", f"bytes={nbytes}", url)
        return url + ("&" if "?" in url else "?") + f"bytes={nbytes}"
    return url


def probe(url: str, nbytes: int, max_time: float) -> ProbeResult:
    """Download up to `nbytes` from `url`, giving up after `max_time` seconds.

    Runs the transfer in a worker thread and joins with a hard deadline, so
    the caller gets an answer in max_time (+~0.2 s) even if a socket call
    is stuck. On timeout the throughput is computed from what arrived,
    which is exactly the "crawling" signal we're looking for.
    """
    url = _sized_url(url, nbytes)
    state = {"got": 0, "http": None, "error": None, "done": False}
    start = time.monotonic()

    def worker() -> None:
        req = urllib.request.Request(
            url,
            headers={
                # Servers that support ranges send only nbytes; for those
                # that don't, we stop reading at nbytes anyway.
                "Range": f"bytes=0-{nbytes - 1}",
                "Cache-Control": "no-cache",
                "Accept-Encoding": "identity",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=max(1.0, min(max_time, 10.0))) as r:
                state["http"] = r.status
                while state["got"] < nbytes:
                    if time.monotonic() - start >= max_time:
                        state["error"] = "timeout"
                        return
                    chunk = r.read1(min(65536, nbytes - state["got"]))
                    if not chunk:
                        break
                    state["got"] += len(chunk)
        except urllib.error.HTTPError as e:
            state["http"] = e.code
            state["error"] = f"HTTP {e.code}"
        except (socket.timeout, TimeoutError):
            state["error"] = "timeout"
        except urllib.error.URLError as e:
            state["error"] = str(e.reason)
        except Exception as e:  # noqa: BLE001 - any failure is a data point
            state["error"] = f"{type(e).__name__}: {e}"
        finally:
            state["done"] = True

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(max_time + 0.2)
    if not state["done"]:
        state["error"] = state["error"] or "timeout"

    elapsed = min(max(time.monotonic() - start, 1e-3), max_time + 0.2)
    got = state["got"]
    http = state["http"]
    complete = got >= nbytes
    inconclusive = http is not None and not (200 <= http < 300)
    if inconclusive:
        mbps = None
    else:
        mbps = round(got * 8 / elapsed / 1_000_000, 3)
    return ProbeResult(
        url=url,
        bytes=got,
        elapsed=round(elapsed, 3),
        http=http,
        error=state["error"],
        complete=complete,
        inconclusive=inconclusive,
        mbps=mbps,
    )


def gateway_reachable(host: str, port: int = 443, timeout: float = 2.0) -> bool | None:
    """True if the LAN gateway answers at all (a refused connection still
    proves it's there). None if no gateway is configured."""
    if not host:
        return None
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except ConnectionRefusedError:
        return True
    except OSError:
        return False
