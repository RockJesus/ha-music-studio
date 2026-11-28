# HA Music Studio

Home Assistant custom integration that taps Music Assistant's real-time PCM waveform and emits a compact 48-band FFT stream for the `ha-music` card.

## What it does

- Connects to the local Music Assistant MilkDrop visualizer relay.
- Opens its own Music Assistant connection (using `music-assistant-client`) with the server URL and a long-lived token you create in Music Assistant; both are stored in your Home Assistant config entry, never in this repository. Nothing is read from the Music Assistant integration's config entry.
- Collapses the 200–300 fps PCM feed into **30 fps, 48 log-spaced bands**.
- Pushes the bands over a Home Assistant WebSocket command: `ha_music_studio/subscribe`.
- Fetches the current track's lyrics through Music Assistant's native `metadata/get_track_lyrics`, parses LRC, and pushes synchronized lines plus the active line index over `ha_music_studio/subscribe_lyrics`.
- Exposes a same-origin Sendspin WebSocket relay for the card's **This device** browser player, with one-time tickets; the browser then plays audio locally through Music Assistant.
- Owns the Music Assistant queue: bounded queue windows over `ha_music_studio/subscribe_queue`, and queue control (play item, move, remove, clear, shuffle, repeat, transport, seek) over `ha_music_studio/queue_command`. Cards no longer need Supervisor ingress, `mass_queue`, or a local MA websocket.

## Compatibility

| HA Music Studio | ha-music card | Protocol |
|---|---|---|
| `v0.7.0` and newer | `v2.17.0` and newer | `1` |

Upgrade the integration first, then the card. Every WebSocket event carries a `protocol` field; clients must reject a different version instead of rendering stale data.

## Requirements

- Music Assistant 2.10+ with the MilkDrop visualizer provider available (the Music Assistant *integration* in Home Assistant is optional — this integration talks to Music Assistant directly).
- A Music Assistant long-lived token: Music Assistant → Settings → Security → create a token.
- A player that is actually playing; when no player is active the stream stays idle.

## Install

Install through Marketplace as an `integration`, restart Home Assistant, then add **HA Music Studio** in Settings → Devices & Services and enter the Music Assistant webserver URL (for example `http://192.168.1.21:8095`) plus the token you created. The entry validates the connection before it is saved; if Music Assistant is down at startup the setup retries automatically.

The `ha-music` card is bundled with this integration (`custom_components/ha_music_studio/www/ha-music.js`) and is registered as a frontend module on startup, so installing the integration is all you need — there is no separate card install step.

### The card is part of this integration

The card talks only to this integration's WebSocket API (queue, progress, palette, spectrum) and is useless without it, so it ships here instead of as a separate HACS plugin. The bundle is served from `/ha_music_studio_files/ha-music.js` with the integration version as cache buster.

If you previously installed the card as a HACS plugin or dropped it into `www/`, remove that dashboard resource: two copies would define the same custom elements twice. The integration detects the old resource, logs a warning, and keeps the bundled copy off until it is gone.

If an older release left `custom_components/ha_music_analysis` behind, delete that folder yourself (or through Marketplace); this integration only talks to Music Assistant and never removes other integrations' folders.

Upgrade the integration first, then hard-refresh the dashboard once so the browser picks up the new bundle.

## Card source and browser state

The bundled card is built from [RockJesus/ha-music](https://github.com/RockJesus/ha-music/tree/v2.60.0/card-src) (`card-src/` at tag `v2.60.0`): run `npm --prefix card-src run build`, which writes `ha-music.js`, then copy it to `custom_components/ha_music_studio/www/ha-music.js`.

The card keeps what you change in the players drawer (which players are shown, their order, and which floating player was removed) in browser storage only — it never rewrites the dashboard configuration it is placed on. The browser player likewise registers with Music Assistant only after you press **Connect** on the *This device* row, so opening a dashboard no longer creates a player per browser.
