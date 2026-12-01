"""Own Music Assistant client for HA Music Studio.

The integration opens its own connection with the URL and token the user
enters in the config flow; it never touches the Music Assistant integration's
config entry or its runtime client.
"""

from __future__ import annotations

import asyncio
import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from music_assistant_client import MusicAssistantClient

from .const import DOMAIN

DATA_CLIENT = "mass_client"
DATA_TASK = "mass_supervisor"

STATE_READY_TIMEOUT = 20.0
RECONNECT_MIN = 5.0
RECONNECT_MAX = 60.0

_LOGGER = logging.getLogger(__name__)


def get_mass(hass: HomeAssistant) -> MusicAssistantClient | None:
    """Return this integration's Music Assistant client, if connected."""
    return hass.data.get(DOMAIN, {}).get(DATA_CLIENT)


async def _connect_once(
    hass: HomeAssistant, url: str, token: str
) -> tuple[MusicAssistantClient, asyncio.Task]:
    """Connect, start listening and return the client with its listener task."""
    client = MusicAssistantClient(url.rstrip("/"), async_get_clientsession(hass), token)
    await client.connect()

    # connect() only opens the socket: the client keeps no players or queues
    # until listening starts. Without this the local state stays empty and
    # player lookups (spectrum target, grouping) treat every player as gone.
    ready = asyncio.Event()
    listener = asyncio.create_task(
        client.start_listening(ready), name="ha_music_studio listen"
    )
    try:
        await asyncio.wait_for(ready.wait(), timeout=STATE_READY_TIMEOUT)
    except TimeoutError:
        _LOGGER.warning(
            "Music Assistant state not ready after %ss; continuing",
            int(STATE_READY_TIMEOUT),
        )
    if listener.done():
        error = listener.exception()
        await client.disconnect()
        raise ConnectionError(
            f"Music Assistant listener stopped: {error or 'connection closed'}"
        )
    _LOGGER.debug(
        "Music Assistant state loaded: %s players, %s queues",
        len(client.players.players),
        len(client.player_queues.player_queues),
    )
    return client, listener


async def _async_supervise(
    hass: HomeAssistant,
    url: str,
    token: str,
    client: MusicAssistantClient,
    listener: asyncio.Task,
) -> None:
    """Reconnect with backoff whenever the Music Assistant connection drops.

    A Music Assistant server restart (or any dropped socket) ends
    ``start_listening`` for good: the client cannot be restarted, so a fresh
    client is built and swapped into ``hass.data`` so every caller that looks
    the client up on demand picks up the new connection.
    """
    delay = RECONNECT_MIN
    while not hass.is_stopping:
        try:
            await listener
        except asyncio.CancelledError:
            return
        except Exception as err:  # noqa: BLE001 - any exit means "link lost"
            _LOGGER.debug("Music Assistant listener ended: %s", err)
        if hass.is_stopping:
            return
        _LOGGER.warning(
            "Music Assistant connection lost; reconnecting in %ss", int(delay)
        )
        await asyncio.sleep(delay)
        while not hass.is_stopping:
            try:
                client, listener = await _connect_once(hass, url, token)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - keep retrying
                _LOGGER.warning("Reconnecting to Music Assistant failed: %s", err)
                delay = min(delay * 2, RECONNECT_MAX)
                await asyncio.sleep(delay)
                continue
            hass.data.setdefault(DOMAIN, {})[DATA_CLIENT] = client
            delay = RECONNECT_MIN
            _LOGGER.info("Music Assistant connection restored")
            break


async def async_open_client(
    hass: HomeAssistant, url: str, token: str
) -> MusicAssistantClient:
    """Open our own Music Assistant client and keep it connected."""
    client, listener = await _connect_once(hass, url, token)
    data = hass.data.setdefault(DOMAIN, {})
    data[DATA_CLIENT] = client
    # A background task, not async_create_task: the supervisor runs for the
    # lifetime of the entry and would otherwise make bootstrap wait for it.
    data[DATA_TASK] = hass.async_create_background_task(
        _async_supervise(hass, url, token, client, listener),
        "ha_music_studio supervisor",
    )
    return client
