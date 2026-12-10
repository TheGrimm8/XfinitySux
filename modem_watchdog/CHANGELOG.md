# Changelog

## 1.1.0
- Discord notifications via webhook. The main one: "Internet is back",
  sent the moment recovery is confirmed, with how long the internet was down,
  when it was detected, any modem restarts, and current throughput. Optional
  messages for restarts starting and for problems.
- Messages that can't be sent during an outage are queued on disk and
  delivered, in order, once the internet is back.
- "Send test message" button in Settings.
- Outages are tracked from the first failed check, survive add-on
  restarts, and are summarized in HA notifications and the event log.
- Live "Internet down for …" timer in the panel during an outage.
- Timezone data in the image, so event-log times use your local time.

## 1.0.0
- First release: throughput-based detection, confirmation against a second
  provider, LAN check, power cycle with boot/recovery wait, exponential
  backoff, failsafes, web panel with history chart, event log and settings.
