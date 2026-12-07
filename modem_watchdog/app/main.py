"""Modem Watchdog add-on entry point."""

from __future__ import annotations

import json
import logging
import os
import signal
import threading

from store import DATA_DIR, History, Settings, State
from watchdog import Watchdog
from web import make_server

PORT = int(os.environ.get("PORT", "8099"))


def _log_level() -> str:
    try:
        with open(os.path.join(DATA_DIR, "options.json")) as f:
            return json.load(f).get("log_level", "info").upper()
    except (OSError, ValueError):
        return "INFO"


def main():
    logging.basicConfig(
        level=_log_level(),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    os.makedirs(DATA_DIR, exist_ok=True)

    wd = Watchdog(Settings(), State(), History())
    srv = make_server(wd, PORT)
    threading.Thread(target=srv.serve_forever, daemon=True, name="web").start()
    logging.info("Panel listening on :%d", PORT)

    def shutdown(*_):
        logging.info("Shutting down")
        wd.stop()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    wd.run()
    srv.shutdown()


if __name__ == "__main__":
    main()
