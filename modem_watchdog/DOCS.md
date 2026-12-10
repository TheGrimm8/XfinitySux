# Modem Watchdog

Detects the "connected but crawling" internet failure (pings still work, real
throughput ~0.01 Mbit/s) and power-cycles your modem through a smart plug. It
waits for the modem to come back before checking again, and backs off so it
can never get stuck in a restart loop.

## Setup

1. Start the add-on and open **Modem Watchdog** in the sidebar.
2. Under **Settings**, choose the switch your modem is plugged into.
3. Check **Router (UDM) IP** (default `192.168.1.1`) and save.
4. Watch it for a few minutes: the quick-check strip should be all green and
   the throughput tile should show a healthy number.
5. Optional: press **Restart modem** once to watch a full cycle end to end.

If your smart plug has a "power-on behavior" setting, set it to **On**.

## How detection works

| Stage | What happens | Default |
|---|---|---|
| Quick check | Download ~50 KB; it must finish within 3 s | every 5 s |
| Suspect | After a failed quick check, re-check 1 s later | 2 failures |
| Confirm | LAN check, then a short test against **both** providers in parallel | 6 s limit |
| Restart | Power off, power on, wait for boot, wait for throughput | |
| Full test | 2 MB download; catches partial slowdowns | every 10 min |

Detection takes about 15–20 s from the moment the line breaks to the moment
the modem is switched off. The settings card shows the worst case for your
current settings.

A restart happens only when **all** of these are true:

- The add-on can reach your router. If not, it's a LAN or HA problem and a
  modem restart wouldn't help.
- The primary test is slow.
- A test against a second provider is also slow. If the second one is fine,
  the first provider was having a bad moment.
- Backoff allows it.

## Restart-loop protection

- Nothing is tested while the modem is booting. A restart has a fixed boot
  wait (3 min), then tests until throughput is back (up to 12 min), then a
  settle period.
- If a restart doesn't fix things, the next one waits 15 → 30 → 60 → 120 min
  (cap). During a real ISP outage that means one attempt every 2 hours, not a
  loop.
- The backoff only resets after the line has stayed healthy for 30 min after
  a restart. A connection that flaps (fine for a minute after each restart,
  then broken again) still backs off.
- **Automatic restarts** (top-right toggle) turns restarting off entirely. The
  add-on keeps monitoring and logging, which is useful for collecting evidence
  for your ISP.

## Failsafes

- The power-on command is retried for several minutes if HA doesn't answer.
- If the add-on is stopped mid-cycle, it turns the modem on as it shuts down.
  If that fails, it turns the modem on at the next start.
- If the modem switch is off for more than 2 minutes outside a restart, it is
  turned back on. You can turn this off.

## Entities and notifications

The add-on publishes these entities, which you can use in dashboards and
automations:

- `sensor.modem_watchdog_throughput`: last full test, Mbit/s
- `sensor.modem_watchdog_status`: current phase, with restart counts as
  attributes

They are re-created whenever the add-on updates them, so after an HA restart
they reappear within a few seconds.

Notifications go to HA's notification panel and the logbook. To also get a
phone push, set **Notify service**, e.g. `mobile_app_my_phone`. A push sent
while the internet is down arrives once it's back. For Discord, see below.

## Discord notifications

1. In Discord, open the channel's settings: **Edit Channel → Integrations →
   Webhooks → New Webhook**, then **Copy Webhook URL**.
2. In the panel's Settings, paste it into **Discord → Webhook URL** and press
   **Send test message**.
3. Optional: put your Discord user ID in **Ping** to get pinged. To find it,
   turn on Settings → Advanced → Developer Mode in Discord, then right-click
   your name → Copy User ID. Use `role:ID` to ping a role instead.
4. Save settings.

| Message | Default | When |
|---|---|---|
| ✅ Internet is back | On | The internet is confirmed working again after an outage |
| 🔄 Restarting modem | Off | A power cycle starts |
| ⚠️ Problems | On | Switch unreachable, modem found off, a restart that didn't help |

The **Internet is back** message gives:

- how long the internet was down, and the start and end times, shown in your
  own timezone
- how it recovered (a restart, or on its own)
- every modem restart during the outage
- how long detection took
- the current throughput

Downtime is counted from the first failed check until throughput is
confirmed back. The real start can be up to one quick-check interval (5 s)
earlier.

While the internet is down, Discord can't be reached either. Messages wait
in a queue that's saved to disk, so it survives add-on restarts, and are sent
in order as soon as the internet is back. A message that arrives more than
2 minutes late says so in its footer. The status line in the panel shows how
many messages are waiting.

Treat the webhook URL like a password: anyone who has it can post in that
channel. It's stored only in the add-on's own data folder.

## Data usage

With the defaults, test traffic is about 35 GB a month, around 3 % of
Xfinity's 1.2 TB cap. The settings card shows the estimate for your current
settings. To lower it, make quick checks less frequent: every 10 s halves
quick-check traffic and makes worst-case detection about 5 s longer.

## Test servers

- Primary: Cloudflare's speed-test endpoint.
- Secondary: Hetzner, Ashburn VA.

You can swap either for any large file on a server that supports HTTP Range
requests. If a server answers with an error (rate limit, 404), the result
counts as *inconclusive*. That never triggers a restart, and the panel shows
it as a gray square.

## Getting it fixed for good

If restarts are frequent, open the UniFi Cable Modem's status page the next
time the panel shows **Suspect** or **Degraded**. Turn off automatic restarts
for a while to catch it in the broken state. Look for:

- T3/T4 timeouts
- "partial service"
- upstream transmit power above ~51 dBmV
- downstream SNR below ~33 dB

Those readings, plus this add-on's event log, are what get a technician sent
out to check the line.
