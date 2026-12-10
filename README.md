# Modem Watchdog: Home Assistant app (add-on)

Detects "connected but crawling" internet failures in under 30 seconds and
power-cycles your modem through a smart plug. Includes a sidebar panel with
live status, a throughput history chart, an event log and all settings, and
can tell you on Discord when the internet is back and how long it was down.

The add-on itself is in [`modem_watchdog/`](modem_watchdog/). Full
documentation is in [`modem_watchdog/DOCS.md`](modem_watchdog/DOCS.md), which
is also shown in the add-on's Documentation tab.

## Install from GitHub (easy updates)

Home Assistant now calls add-ons **Apps**. In HA, go to **Settings → Apps**,
open the app store, then **⋮ → Repositories**, and add
`https://github.com/TheGrimm8/XfinitySux`, then install **Modem Watchdog**
and follow steps 5–6 below.

## Install as a local add-on

1. Get access to your HA config folders, for example with the **Samba share**
   or **Advanced SSH & Web Terminal** add-on.
2. Copy the `modem_watchdog` folder into the `addons` share, so you have
   `/addons/modem_watchdog/config.yaml`.
3. In HA, go to **Settings → Apps** and open the app store. Open the ⋮ menu,
   choose **Check for updates**, then reload the page.
4. **Modem Watchdog** appears in the local section of the store. Install it. HA builds it
   on your machine, which takes a minute or two.
5. Turn on **Start on boot**, **Watchdog** and **Show in sidebar**, then start it.
6. Open **Modem Watchdog** in the sidebar and choose your modem's switch in
   Settings.

To ship an update, bump `version` in `modem_watchdog/config.yaml`.

## Uninstalling the old YAML version

If you installed the earlier `modem_watchdog.yaml` package, delete it (and
`/config/scripts/wan_check.sh`) before starting this add-on. Otherwise both
will try to restart the modem.

## Requirements

- Home Assistant OS or Supervised (add-ons need the Supervisor)
- 64-bit hardware (amd64 or aarch64, e.g. a Pi 4/5 or an x86 box)
- The modem's smart plug exposed in HA as a `switch.*` entity
