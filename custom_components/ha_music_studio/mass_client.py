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

STATE_READY_TIMEOUT = 20.0

_LOGGER = logging.getLogger(__name__)


def get_mass(hass: HomeAssistant) -> MusicAssistantClient | None:
    """Return this integration's Music Assistant client, if connected."""
    return hass.data.get(DOMAIN, {}).get(DATA_CLIENT)


async def async_open_client(
    hass: HomeAssistant, url: str, token: str
) -> MusicAssistantClient:
    """Open and connect our own Music Assistant client."""
    client = MusicAssistantClient(
        url.rstrip("/"), async_get_clientsession(hass), token
    )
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
    except asyncio.TimeoutError:
        _LOGGER.warning(
            "Music Assistant state not ready after %ss; continuing",
            int(STATE_READY_TIMEOUT),
        )
    if listener.done() and listener.exception() is not None:
        _LOGGER.warning("Music Assistant listener stopped: %s", listener.exception())
    _LOGGER.debug(
        "Music Assistant state loaded: %s players, %s queues",
        len(client.players.players),
        len(client.player_queues.player_queues),
    )
    return client
