"""HA Music Studio: server-side realtime spectrum for the HA Music card."""

from __future__ import annotations

import logging
import time
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_TOKEN, CONF_URL
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval

from .browse import async_register_browse_api
from .const import DOMAIN
from .effects import async_register_effects_api
from .frontend import async_register_card
from .lyrics import async_register_lyrics_api
from .mass_client import DATA_CLIENT, DATA_TASK, async_open_client
from .progress import async_register_progress_api
from .queue import async_register_queue_api
from .spectrum import async_register_websocket_api
from .webplayer import (
    async_prune_ma_web_players,
    async_prune_web_players,
    async_register_web_player_api,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[str] = []

PRUNE_INTERVAL = timedelta(minutes=20)

MA_WATCH_INTERVAL = timedelta(seconds=60)
MA_WATCH_WINDOW = timedelta(minutes=15)
MA_WATCH_DEAD_TICKS = 3
MA_WATCH_MAX_RELOADS = 2
PRUNE_MIN_AGE_HOURS = 0.5
PRUNE_SAME_NAME_HOURS = 0.01


async def _async_ma_player_health(hass: HomeAssistant) -> tuple[int, int]:
    """Count Music Assistant media_player entities that are currently unusable."""
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    entity_ids = [
        item.entity_id
        for item in registry.entities.values()
        if item.platform == "music_assistant" and item.domain == "media_player"
    ]
    if not entity_ids:
        return (0, 0)
    dead = 0
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            dead += 1
    return (dead, len(entity_ids))


async def _async_reload_music_assistant(hass: HomeAssistant) -> bool:
    """Reload the Music Assistant config entry once, if it is still loaded."""
    entries = hass.config_entries.async_entries("music_assistant")
    for entry in entries:
        if entry.state.name != "LOADED":
            continue
        _LOGGER.warning(
            "Music Assistant players are all unavailable after start; reloading entry %s",
            entry.entry_id,
        )
        try:
            await hass.config_entries.async_reload(entry.entry_id)
        except Exception as err:  # noqa: BLE001 - 守护任务不能把集成拖崩
            _LOGGER.warning("Music Assistant reload failed: %s", err)
            return False
        return True
    return False


async def _async_prune_stale_web_players(hass: HomeAssistant) -> None:
    """定期清掉浏览器换身份后留下的 Web 播放器实体。

    每次清缓存/换浏览器都会产生一个新的 Sendspin client id，旧实体一直挂在
    实体表里（web_linux、web_linux_2 …）。在线会话保持可用状态，永远不会被
    选中；只有长期 unavailable 的才会被删掉，删掉后浏览器会重新注册。
    """
    try:
        removed, errors = await async_prune_web_players(
            hass,
            keep="",
            min_age_hours=PRUNE_MIN_AGE_HOURS,
            same_name_age_hours=PRUNE_SAME_NAME_HOURS,
        )
    except Exception as err:  # noqa: BLE001 - 清理失败不能影响集成运行
        _LOGGER.warning("Web player prune failed: %s", err)
        return
    if removed or errors:
        _LOGGER.info("Web player prune: removed=%s errors=%s", removed, errors)
    try:
        dropped, drop_errors = await async_prune_ma_web_players(hass)
    except Exception as err:  # noqa: BLE001 - 清理失败不能影响集成运行
        _LOGGER.warning("Music Assistant web player prune failed: %s", err)
        return
    if dropped or drop_errors:
        _LOGGER.info(
            "Music Assistant web player prune: removed=%s errors=%s",
            dropped,
            drop_errors,
        )


async def _async_refresh_state(hass: HomeAssistant) -> None:
    """Re-read players and queues from Music Assistant."""
    client = hass.data.get(DOMAIN, {}).get(DATA_CLIENT)
    if client is None:
        raise HomeAssistantError("HA Music Studio is not connected")
    await client.players.fetch_state()
    await client.player_queues.fetch_state()


async def _handle_refresh(call: ServiceCall) -> None:
    """Refresh players and queues from Music Assistant."""
    await _async_refresh_state(call.hass)


def _async_register_services(hass: HomeAssistant) -> None:
    """Register services so the card can confirm the backend is live."""
    if hass.services.has_service(DOMAIN, "refresh"):
        return
    hass.services.async_register(DOMAIN, "refresh", _handle_refresh)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a config entry."""
    data = hass.data.setdefault(DOMAIN, {})
    # 启动宽限用：刚起来时 Music Assistant 实体还没恢复，别急着判死。
    data.setdefault("started_at", time.time())
    url = str(entry.data.get(CONF_URL) or "")
    token = str(entry.data.get(CONF_TOKEN) or "")
    if not url or not token:
        raise ConfigEntryNotReady("Music Assistant URL and token are required")

    if data.get(DATA_CLIENT) is None:
        try:
            data[DATA_CLIENT] = await async_open_client(hass, url, token)
        except Exception as err:
            raise ConfigEntryNotReady(
                f"Music Assistant at {url} is not reachable"
            ) from err
    data[CONF_URL] = url
    data[CONF_TOKEN] = token

    await async_register_card(hass)
    if not data.get("ws_registered"):
        async_register_websocket_api(hass)
        async_register_lyrics_api(hass)
        await async_register_queue_api(hass)
        await async_register_progress_api(hass)
        await async_register_effects_api(hass)
        await async_register_web_player_api(hass)
        await async_register_browse_api(hass)
        _async_register_services(hass)
        data["ws_registered"] = True
    if data.get("prune_stop") is None:
        async def _prune_tick(now) -> None:
            await _async_prune_stale_web_players(hass)

        data["prune_stop"] = async_track_time_interval(hass, _prune_tick, PRUNE_INTERVAL)
    if data.get("ma_watch_stop") is None:
        import time

        started = time.monotonic()
        watch = {"dead": 0, "reloads": 0}

        async def _ma_watch_tick(now) -> None:
            if time.monotonic() - started > MA_WATCH_WINDOW.total_seconds():
                stop = data.pop("ma_watch_stop", None)
                if stop is not None:
                    stop()
                _LOGGER.info(
                    "Music Assistant start guard finished: reloads=%s", watch["reloads"]
                )
                return
            dead, total = await _async_ma_player_health(hass)
            if not total or dead < total:
                watch["dead"] = 0
                return
            watch["dead"] += 1
            if watch["dead"] < MA_WATCH_DEAD_TICKS:
                return
            watch["dead"] = 0
            if watch["reloads"] >= MA_WATCH_MAX_RELOADS:
                _LOGGER.info(
                    "Music Assistant start guard: %s player(s) still unavailable, giving up",
                    total,
                )
                return
            watch["reloads"] += 1
            await _async_reload_music_assistant(hass)

        data["ma_watch_stop"] = async_track_time_interval(
            hass, _ma_watch_tick, MA_WATCH_INTERVAL
        )
    _LOGGER.info("HA Music Studio started")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the entry, close the connection and forget its credentials."""
    data = hass.data.get(DOMAIN, {})
    prune_stop = data.pop("prune_stop", None)
    if prune_stop is not None:
        prune_stop()
    ma_watch_stop = data.pop("ma_watch_stop", None)
    if ma_watch_stop is not None:
        ma_watch_stop()
    supervisor = data.pop(DATA_TASK, None)
    if supervisor is not None:
        supervisor.cancel()
    client = data.pop(DATA_CLIENT, None)
    data.pop(CONF_URL, None)
    data.pop(CONF_TOKEN, None)
    if client is not None:
        await client.disconnect()
    return True
