<h1 align="center">HA Music Studio</h1>

<p align="center"><b>Real-time spectrum, synced lyrics and full queue control for Music Assistant — with the <code>ha-music</code> Lovelace card bundled in.</b></p>

<p align="center">把 Music Assistant 的实时频谱、歌词和播放队列搬进 Home Assistant，并附带一张开箱即用的 <code>ha-music</code> 卡片。</p>

<p align="center">
  <a href="https://github.com/RockJesus/ha-music-studio/releases"><img src="https://img.shields.io/github/v/release/RockJesus/ha-music-studio?style=flat-square&color=41BDF5" alt="Release"></a>
  <a href="https://github.com/hacs/integration"><img src="https://img.shields.io/badge/HACS-Integration-41BDF5.svg?style=flat-square" alt="HACS Integration"></a>
  <a href="https://github.com/RockJesus/ha-music-studio/actions/workflows/validate.yaml"><img src="https://img.shields.io/github/actions/workflow/status/RockJesus/ha-music-studio/validate.yaml?branch=master&label=HACS%20%2B%20Hassfest&style=flat-square" alt="Validate"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/RockJesus/ha-music-studio?style=flat-square" alt="License"></a>
</p>

<p align="center">
  <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=RockJesus&amp;repository=ha-music-studio&amp;category=integration"><img src="https://my.home-assistant.io/badges/hacs_repository.svg" alt="Open in HACS"></a>
</p>

<p align="center"><img src="https://raw.githubusercontent.com/RockJesus/ha-music/v2.67.14/docs/preview-cyber.webp" alt="ha-music card, cyberpunk theme" width="720"></p>

---


## 中文概览

**集成部分**：连接 Music Assistant，把它的实时 PCM 波形压成 30fps、96 段对数频谱（低频 8192 点长窗、中高频 2048 点短窗），连同歌词、播放队列一起通过 Home Assistant WebSocket 推给前端；同时为卡片提供一个同源的 Sendspin 中继，让浏览器可以直接在本机出声。

**`ha-music` 卡片**（随集成分发，无需单独安装）：

- **七套主题**：极光、赛博朋克、液态玻璃、天鹅绒、黑白、日落、海洋，顶部 / 侧边栏 / 右下角三个迷你播放器可各自配色；封面取色驱动氛围光。
- **真实频谱**：频谱由集成从 Music Assistant 的 PCM 波形算出，低频 / 中频 / 高频各自跟随本段能量与瞬态起伏，中/高段按各自近期峰值做半自适应抬升，强高频自动回收，高频噪底铺满时减少抬升，低/中/高三段逐柱冲击与瞬态，突出底鼓、人声起音和镲片/齿音，柱顶带近一秒峰值保持帽，静音段不放大底噪，卡片只负责渲染，不做 FFT、不读音频分析服务；柱状、环形进度、频谱进度条三种形态；封面外圈也按角度映射整条频谱。
- **歌词**：由集成调用 Music Assistant 原生歌词接口并解析 LRC，带当前行高亮、逐行填充、±0.5 秒偏移与跨页面悬浮窗。
- **自适应布局**：`full` / `compact` / `mini` 三档，按卡片宽高自动切换，sections 视图里随格子填满，不出现裁切或留白。
- **多播放器抽屉**：切换、加入分组、拖动排序，抽屉状态只存在浏览器本地，不会改写你所在的仪表盘。
- **本机播放**：在抽屉的「此设备」一行点 **连接** 后，浏览器通过 Sendspin 播放，Music Assistant 会自动生成对应 `media_player`；打开仪表盘不会自动注册播放器。
- **自动清理**：关掉的标签页会在 Music Assistant 里留下一条 `Web ...` 播放器，集成每 20 分钟复查一次，连续三次（约 1 小时）判定已无会话的浏览器播放器会被连同配置一起删掉；在播放、暂停、以及 Home Assistant 里仍留有 `media_player` 实体的会话都不会被碰；集成启动后的前 30 分钟不判生死，避免把重启期间暂时不可用的实体当成僵尸。抽屉里的「清理已下线的浏览器播放器」可以立刻手动清。

Cards talk only to this integration's WebSocket API, so the card is useless without it — that is why it ships here instead of as a separate HACS plugin.

## What it does

- Connects to the local Music Assistant MilkDrop visualizer relay and collapses its 200–300 fps PCM feed into **30 fps, 96 log-spaced bands** (8192-point long window for bass, 2048-point window above 250Hz).
- Opens its **own** Music Assistant connection (`music-assistant-client`) with a server URL and long-lived token that you create in Music Assistant. Both live in your config entry and are never read from the Music Assistant integration's entry.
- Pushes spectrum over `ha_music_studio/subscribe`, and fetches lyrics through Music Assistant's native `metadata/get_track_lyrics`, parsing LRC and sending lines plus the active index over `ha_music_studio/subscribe_lyrics`.
- Exposes a same-origin Sendspin WebSocket relay with one-time tickets for the card's **This device** browser player.
- Owns the Music Assistant queue: bounded windows over `ha_music_studio/subscribe_queue`, and play / move / remove / clear / shuffle / repeat / transport / seek over `ha_music_studio/queue_command`. No Supervisor ingress, no `mass_queue`, no local MA websocket needed on the card side.

## Compatibility

| HA Music Studio | `ha-music` card | Protocol |
|---|---|---|
| `v0.7.0` and newer | `v2.17.0` and newer | `1` |

Upgrade the integration first, then the card. Every WebSocket event carries a `protocol` field; clients must reject a different version instead of rendering stale data.

## Requirements

- **Music Assistant 2.10+** with the MilkDrop visualizer provider available. The Music Assistant *integration* in Home Assistant is optional — this integration talks to Music Assistant directly.
- A **Music Assistant long-lived token**: Music Assistant → Settings → Security → create a token.
- A player that is actually playing — when nothing plays, the stream stays idle.

## Install

1. Add this repository to HACS as an **Integration** (or use the button above) and install it.
2. Restart Home Assistant.
3. Go to **Settings → Devices & Services → Add Integration → HA Music Studio**.
4. Enter your Music Assistant webserver URL (for example `http://music-assistant.local:8095`) and the token you created. The entry validates the connection before saving; if Music Assistant is unreachable at startup, setup retries automatically.

The `ha-music` card ships inside the integration (`custom_components/ha_music_studio/www/ha-music.js`) and is registered as a frontend module on startup — installing the integration is the whole install, there is no separate card step. The bundle is served from `/ha_music_studio_files/ha-music.js` with the integration version as cache buster.

### If you installed the card separately before

The card talks only to this integration's WebSocket API, so it now lives here instead of being a standalone HACS plugin. Remove the old dashboard resource if you added one by hand or through HACS — two copies would define the same custom elements twice. The integration detects the old resource, logs a warning, and keeps the bundled copy off until it is gone.

If an older release left `custom_components/ha_music_analysis` behind, delete that folder yourself (or through HACS); this integration only talks to Music Assistant and never removes other integrations' folders.

After upgrading, hard-refresh the dashboard once so the browser picks up the new bundle.

## Services

- `ha_music_studio.refresh` — re-read the player and queue list from Music Assistant without restarting Home Assistant. Handy right after Music Assistant restarts or a new player comes online.

## Card source and browser state

The bundled card is built from [RockJesus/ha-music](https://github.com/RockJesus/ha-music/tree/v2.67.14/card-src) (`card-src/` at tag `v2.67.14`): run `npm --prefix card-src run build`, which writes `ha-music.js`, then copy it to `custom_components/ha_music_studio/www/ha-music.js`.

What you change in the card's players drawer (which players are shown, their order, and which floating player was removed) stays in browser storage — the card never rewrites the dashboard it is placed on. The browser player likewise registers with Music Assistant only after you press **Connect** on the *This device* row, so opening a dashboard no longer creates a player per browser. Settings are therefore per browser and per device.

## License

See [LICENSE](LICENSE).
