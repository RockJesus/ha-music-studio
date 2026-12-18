"""Local browser Sendspin player bridge for the HA Music card."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from typing import Any
from urllib.parse import urlparse

import voluptuous as vol
from aiohttp import ClientConnectionError, WSMsgType, web

try:  # aiohttp < 3.9 没有 ClientConnectionResetError
    from aiohttp import ClientConnectionResetError
except ImportError:  # pragma: no cover - 只在老版本 aiohttp 上走到
    ClientConnectionResetError = ConnectionError  # type: ignore[assignment,misc]

# 浏览器那头断开时，向它写帧会抛这两类异常：都属于「对端没了」，
# 不是逻辑错误，直接结束转发即可。
_PEER_GONE = (ClientConnectionResetError, ClientConnectionError, ConnectionResetError)
from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    DOMAIN,
    WS_PLAYER_PRUNE_MA,
    WS_PLAYER_REMOVE,
    WS_WEB_PLAYER_EXPOSE,
    WS_WEB_PLAYER_PAIR,
    WS_WEB_PLAYER_PRUNE,
    WS_WEB_PLAYER_REGISTER,
    WS_WEB_PLAYER_TICKET,
)

_LOGGER = logging.getLogger(__name__)

# 启动后先别判生死：Music Assistant 的实体在这段时间普遍还是 unavailable。
PRUNE_BOOT_GRACE = 30 * 60

TICKET_TTL = 300
PROXY_PATH = "/api/ha_music_studio/sendspin"
MA_PAIR_COMMAND = "sendspin/pair_web_player"


def _music_assistant_api_url(target: str) -> str:
    """Return the Music Assistant JSON-RPC API URL for a sendspin target."""
    parsed = urlparse(target)
    scheme = "https" if parsed.scheme == "wss" else "http"
    netloc = parsed.hostname or ""
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return f"{scheme}://{netloc}/api"


async def _music_assistant_api_command(
    hass: HomeAssistant, command: str, args: dict[str, Any], message_id: str
) -> Any:
    """Run one authenticated command on the local Music Assistant API."""
    target, token = _music_assistant_connection(hass)
    if not target or not token:
        raise RuntimeError("Music Assistant connection is unavailable")
    payload = {"message_id": message_id, "command": command, "args": args}
    session = async_get_clientsession(hass, verify_ssl=False)
    async with session.post(
        _music_assistant_api_url(target),
        json=payload,
        headers={"Authorization": f"Bearer {token}"},
        ssl=False,
        timeout=40,
    ) as response:
        body = await response.text()
        if response.status != 200:
            raise RuntimeError(
                f"Music Assistant {command} failed ({response.status}): {body[:200]}"
            )
        if not body:
            return None
        try:
            return json.loads(body)
        except ValueError:
            return None


async def _pair_web_player(hass: HomeAssistant, pairing_token: str) -> None:
    """Ask Music Assistant to pair the built-in web player.

    The pairing token names the Sendspin client, so the server can approve the
    browser player without an operator step.  The token only travels to the
    local Music Assistant API; it is never sent back to the browser.
    """
    await _music_assistant_api_command(
        hass, MA_PAIR_COMMAND, {"pairing_token": pairing_token}, "ha-music-pair"
    )


async def _expose_web_player_to_ha(
    hass: HomeAssistant, client_id: str, force: bool = False
) -> None:
    """Make the browser player visible to Home Assistant.

    Music Assistant hides its built-in web players by default, but this card
    plays through the Home Assistant media_player entity, so the player must be
    exposed there.  This also keeps it visible in Music Assistant's own list.

    ``force`` handles the dead corner where Music Assistant already stores
    ``expose_player_to_ha = True`` but Home Assistant has no entity for it (the
    entity was pruned, or the registry lost it across a restart).  Saving the
    same value again reports "no changes", never fires PLAYER_CONFIG_UPDATED,
    and the entity is never rebuilt — the card then waits forever.  Toggling the
    flag off first guarantees a real transition.
    """
    if force:
        stored = await _music_assistant_api_command(
            hass,
            "config/players/get",
            {"player_id": client_id},
            "ha-music-expose-get",
        )
        current = (stored or {}).get("values") if isinstance(stored, dict) else None
        if isinstance(current, dict) and current.get("expose_player_to_ha"):
            await _music_assistant_api_command(
                hass,
                "config/players/save",
                {
                    "player_id": client_id,
                    "values": {"expose_player_to_ha": False},
                },
                "ha-music-expose-reset",
            )
    config = await _music_assistant_api_command(
        hass,
        "config/players/save",
        {
            "player_id": client_id,
            # Music Assistant names this config entry "expose_player_to_ha";
            # a save with an unknown key is silently ignored and never raises
            # PLAYER_CONFIG_UPDATED, so Home Assistant keeps no entity for it.
            "values": {
                "enabled": True,
                "expose_player_to_ha": True,
                "hide_in_ui": False,
            },
        },
        "ha-music-expose",
    )
    # The save answers with the stored PlayerConfig. Verify the flag landed so
    # the card can report a real failure instead of "connected, waiting forever".
    stored = (config or {}).get("values") if isinstance(config, dict) else None
    if isinstance(stored, dict) and stored.get("expose_player_to_ha") is False:
        raise RuntimeError("Music Assistant did not accept expose_player_to_ha")



def _music_assistant_connection(hass: HomeAssistant) -> tuple[str, str]:
    """Return the Music Assistant proxy URL and the token from our own entry.

    Music Assistant exposes an authenticated ``/sendspin`` websocket on its
    main webserver port; that endpoint auto-approves the browser web player.
    """
    from .mass_client import get_mass
    from .token import entry_url

    url = entry_url(hass) or ""
    token = str(hass.data.get(DOMAIN, {}).get("token") or "")
    if not url or not token or get_mass(hass) is None:
        return "", ""
    parsed = urlparse(url)
    if not parsed.hostname:
        return "", ""
    scheme = "wss" if parsed.scheme == "https" else "ws"
    netloc = parsed.hostname
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return f"{scheme}://{netloc}/sendspin", token


class SendspinProxyView(HomeAssistantView):
    """Proxy the browser Sendspin socket to Music Assistant.

    The browser must not receive the Music Assistant token.  This view
    authenticates the upstream Music Assistant proxy itself and then relays
    raw Sendspin frames in both directions.
    """

    url = PROXY_PATH
    name = "api:ha_music_studio:sendspin"
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request) -> web.StreamResponse:
        ticket = str(request.query.get("ticket") or "")
        tickets: dict[str, tuple[float, str]] = self.hass.data[DOMAIN].setdefault(
            "web_player_tickets", {}
        )
        now = time.monotonic()
        for key, (created, _client_id) in list(tickets.items()):
            if now - created > TICKET_TTL:
                tickets.pop(key, None)
        # 配对时 Music Assistant 会主动断开当前 socket，浏览器端 Sendspin
        # 客户端会用同一个 URL 自动重连。ticket 若一次性作废，重连直接 403，
        # 配对永远无法完成。这里保留到 TTL 过期，允许同一客户端重连。
        record = tickets.get(ticket)
        if record is None or now - record[0] > TICKET_TTL:
            return web.Response(status=403, text="invalid or expired ticket")
        client_id = record[1]
        opened_at = time.monotonic()

        target, token = _music_assistant_connection(self.hass)
        if not target or not token:
            return web.Response(status=503, text="music assistant unavailable")

        client = web.WebSocketResponse(
            heartbeat=30, autoping=True, compress=False, max_msg_size=0
        )
        await client.prepare(request)

        session = async_get_clientsession(self.hass, verify_ssl=False)
        try:
            upstream = await session.ws_connect(
                target,
                heartbeat=30,
                autoping=True,
                compress=False,
                max_msg_size=0,
                ssl=False,
                timeout=15,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Sendspin upstream unavailable: %s", err)
            await client.close(code=1011, message=b"sendspin upstream unavailable")
            return client

        if token:
            try:
                await upstream.send_str(
                    json.dumps(
                        {
                            "type": "auth",
                            "token": token,
                            "client_id": client_id,
                        }
                    )
                )
                auth = await asyncio.wait_for(upstream.receive(), timeout=10)
                payload = json.loads(auth.data) if auth.type == WSMsgType.TEXT else {}
                if payload.get("type") != "auth_ok":
                    _LOGGER.warning("Sendspin proxy auth rejected: %s", payload)
                    await upstream.close()
                    await client.close(code=1011, message=b"sendspin auth failed")
                    return client
                # auth_ok 只属于这条代理连接，不能转给浏览器 Sendspin 客户端；
                # 客户端此时正在等待 server/init，收到陌生控制帧会直接断开。
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Sendspin proxy auth failed: %s", err)
                await upstream.close()
                await client.close(code=1011, message=b"sendspin auth failed")
                return client

        async def client_to_upstream() -> None:
            try:
                async for message in client:
                    if message.type == WSMsgType.TEXT:
                        _LOGGER.debug(
                            "sendspin c->u text: %s", str(message.data)[:160]
                        )
                        await upstream.send_str(message.data)
                    elif message.type == WSMsgType.BINARY:
                        await upstream.send_bytes(message.data)
                    elif message.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                        break
            except _PEER_GONE as err:
                # 浏览器一断（尤其 iOS 的 WKWebView 被挂起）这里就会抛
                # ClientConnectionResetError；不接住的话任务以未取回的异常
                # 收场，日志里刷「Task exception was never retrieved」。
                _LOGGER.debug("sendspin c->u closed by peer: %r", err)
            finally:
                if not upstream.closed:
                    await upstream.close()

        async def upstream_to_client() -> None:
            frames = 0
            try:
                async for message in upstream:
                    if message.type == WSMsgType.TEXT:
                        if frames < 5:
                            frames += 1
                            _LOGGER.debug(
                                "sendspin u->c text: %s", str(message.data)[:160]
                            )
                        await client.send_str(message.data)
                    elif message.type == WSMsgType.BINARY:
                        await client.send_bytes(message.data)
                    elif message.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                        break
            except _PEER_GONE as err:
                _LOGGER.debug("sendspin u->c closed by peer: %r", err)
            finally:
                _LOGGER.debug(
                    "sendspin upstream closed code=%s msg=%s",
                    upstream.close_code,
                    str(upstream.exception() or "")[:120],
                )
                if not client.closed:
                    await client.close()

        tasks = [
            asyncio.create_task(client_to_upstream()),
            asyncio.create_task(upstream_to_client()),
        ]
        try:
            _done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            for stream in (client, upstream):
                if not stream.closed:
                    await stream.close()
            # 手机（尤其 iOS 的 App WebView）连上又立刻掉时，症状只是 MA 里
            # 多出一条 available: false 的同名播放器，前端完全看不到原因。
            # 短命会话按 warning 记录，才会进 system_log 供事后定位。
            # 挂起／切后台都会让会话在几秒内正常结束，按 debug 记录，
            # 免得一次会话刷新就刷出几十条 warning。
            _LOGGER.debug(
                "Sendspin session closed: client=%s lived=%.1fs upstream_code=%s client_code=%s",
                client_id,
                time.monotonic() - opened_at,
                upstream.close_code,
                client.close_code,
            )
        return client


def _ma_mass(hass: HomeAssistant) -> Any:
    """Return this integration's own Music Assistant client."""
    from .mass_client import get_mass

    return get_mass(hass)


def _normalize(text: Any) -> str:
    return " ".join(str(text or "").strip().lower().split())


async def _remove_ma_player(hass: HomeAssistant, player_id: str) -> None:
    """Delete a player config from Music Assistant, disabling it first if needed.

    ``config/players/remove`` refuses players whose provider is still active
    ("Can not remove config for an active player"). A browser player that MA
    merely remembers stays registered, so disable it first and let the provider
    drop it, then wipe the config.
    """
    mass = _ma_mass(hass)
    if mass is None:
        raise RuntimeError("Music Assistant client unavailable")

    async def _remove() -> None:
        await mass.send_command("config/players/remove", player_id=player_id)

    try:
        await _remove()
        return
    except Exception as err:  # noqa: BLE001
        text = str(err).lower()
        if "unavailable" not in text and "active" not in text:
            raise

    try:
        await mass.send_command(
            "config/players/save", player_id=player_id, values={"enabled": False}
        )
    except Exception:  # noqa: BLE001
        pass

    last: Exception | None = None
    for _ in range(12):
        await asyncio.sleep(0.5)
        try:
            await _remove()
            return
        except Exception as err:  # noqa: BLE001
            last = err
    if last is not None:
        raise last


def _find_ma_player(
    hass: HomeAssistant, client_id: str, name: str
) -> dict[str, Any] | None:
    """Locate the browser player in Music Assistant's player list."""
    mass = _ma_mass(hass)
    if mass is None:
        return None
    target_name = _normalize(name)
    try:
        players = list(mass.players.players)
    except Exception:  # noqa: BLE001
        return None

    def entry(player: Any) -> dict[str, Any]:
        return {
            "player_id": str(getattr(player, "player_id", "") or ""),
            "name": str(getattr(player, "name", "") or ""),
            "available": bool(getattr(player, "available", True)),
        }

    # 同一台设备每次改名/重建会话都会换一个 client id，MA 里于是留下一串
    # 同名但 already unavailable 的播放器。先按 client id 精确命中，只有它
    # 还活着才直接用；一旦已离线就退到同名候选里挑还活着的那个，避免卡片
    # 抱着僵尸会话一直「等待 Home Assistant 实体」。
    exact = [p for p in players if str(getattr(p, "player_id", "")) == client_id]
    if exact:
        exact.sort(key=lambda p: not bool(getattr(p, "available", True)))
        if getattr(exact[0], "available", True):
            return entry(exact[0])
    if not target_name:
        return entry(exact[0]) if exact else None
    named = [p for p in players if _normalize(getattr(p, "name", "")) == target_name]
    if named:
        named.sort(key=lambda p: not bool(getattr(p, "available", True)))
        return entry(named[0])
    return entry(exact[0]) if exact else None


def _find_entity(hass: HomeAssistant, player_id: str, name: str) -> str | None:
    """Find the Home Assistant media_player backed by this Music Assistant player."""
    target_name = _normalize(name)
    for state in hass.states.async_all("media_player"):
        attrs = state.attributes or {}
        for key in ("mass_player_id", "player_id", "ma_player_id", "active_queue"):
            if str(attrs.get(key) or "") == player_id:
                return state.entity_id
    if target_name:
        for state in hass.states.async_all("media_player"):
            friendly = _normalize(state.attributes.get("friendly_name"))
            if friendly and (friendly == target_name or friendly.endswith(target_name)):
                return state.entity_id
    return None


async def async_register_web_player_api(hass: HomeAssistant) -> None:
    """Register the ticket command and the same-origin Sendspin relay.

    No connection details are captured here: the ticket command and the proxy
    view both resolve the current URL and token on every request, so removing
    and re-adding the entry takes effect without a Home Assistant restart.
    """
    cache = hass.data.setdefault(DOMAIN, {})
    if cache.get("web_player_registered"):
        return
    cache["web_player_registered"] = True

    @websocket_api.websocket_command(
        {
            vol.Required("type"): WS_WEB_PLAYER_TICKET,
            vol.Optional("client_id"): str,
        }
    )
    @callback
    def websocket_web_player_ticket(hass: HomeAssistant, connection, msg) -> None:
        target, token = _music_assistant_connection(hass)
        if not target or not token:
            connection.send_error(
                msg["id"],
                "web_player_unavailable",
                "Music Assistant URL or token is unavailable",
            )
            return
        tickets: dict[str, tuple[float, str]] = hass.data[DOMAIN].setdefault(
            "web_player_tickets", {}
        )
        now = time.monotonic()
        for key, (created, _client_id) in list(tickets.items()):
            if now - created > TICKET_TTL:
                tickets.pop(key, None)
        ticket = secrets.token_urlsafe(32)
        tickets[ticket] = (now, str(msg.get("client_id") or ""))
        connection.send_result(
            msg["id"],
            {
                "ticket": ticket,
                "url": PROXY_PATH,
                "ttl": TICKET_TTL,
                "target": target,
            },
        )

    @websocket_api.websocket_command(
        {
            vol.Required("type"): WS_WEB_PLAYER_PAIR,
            vol.Required("pairing_token"): str,
            vol.Optional("client_id"): str,
        }
    )
    @websocket_api.async_response
    async def websocket_web_player_pair(hass: HomeAssistant, connection, msg) -> None:
        pairing_token = str(msg.get("pairing_token") or "").strip()
        if not pairing_token or len(pairing_token) > 2048:
            connection.send_error(
                msg["id"], "invalid_pairing_token", "Invalid pairing token"
            )
            return
        try:
            await _pair_web_player(hass, pairing_token)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Sendspin web player pairing failed: %s", err)
            connection.send_error(msg["id"], "pairing_failed", str(err)[:200])
            return
        # 暴露给 HA 会触发 MA 重注册播放器，不要在配对后立刻执行；
        # 交给 web_player_expose 在会话稳定后单独调用。
        connection.send_result(msg["id"], {"paired": True})

    @websocket_api.websocket_command(
        {
            vol.Required("type"): WS_WEB_PLAYER_EXPOSE,
            vol.Required("client_id"): str,
        }
    )
    @websocket_api.async_response
    async def websocket_web_player_expose(hass: HomeAssistant, connection, msg) -> None:
        """Expose a stable web player session to Home Assistant.

        Pairing and exposing are deliberately separate: the browser calls this
        only after the Sendspin session has stayed connected, so Music
        Assistant's config save cannot tear down the freshly paired socket.
        """
        client_id = str(msg.get("client_id") or "").strip()
        if not client_id:
            connection.send_error(msg["id"], "invalid_client_id", "Invalid client id")
            return
        try:
            await _expose_web_player_to_ha(hass, client_id)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Sendspin web player expose failed: %s", err)
            connection.send_error(msg["id"], "expose_failed", str(err)[:200])
            return
        connection.send_result(msg["id"], {"exposed": True})

    websocket_api.async_register_command(hass, websocket_web_player_ticket)
    websocket_api.async_register_command(hass, websocket_web_player_pair)
    websocket_api.async_register_command(hass, websocket_web_player_expose)

    @websocket_api.websocket_command(
        {
            vol.Required("type"): WS_WEB_PLAYER_REGISTER,
            vol.Required("client_id"): str,
            vol.Optional("pairing_token"): str,
            vol.Optional("name"): str,
            vol.Optional("timeout"): vol.Coerce(float),
        }
    )
    @websocket_api.async_response
    async def websocket_web_player_register(hass: HomeAssistant, connection, msg) -> None:
        """Pair, expose and resolve the entity in one server-side pass.

        卡片以前自己轮询 4×900ms 曝光、再 40×500ms 找实体，App WebView 挂起一次
        就整轮白跑。现在由集成一次性完成：配对 → 等 MA 挂出播放器 → 曝光 →
        等 HA 出实体，最后把 player_id / entity_id 一起返回。
        """
        client_id = str(msg.get("client_id") or "").strip()
        if not client_id:
            connection.send_error(msg["id"], "invalid_client_id", "Invalid client id")
            return
        pairing_token = str(msg.get("pairing_token") or "").strip()
        name = str(msg.get("name") or "").strip()
        timeout = min(30.0, max(3.0, float(msg.get("timeout") or 12.0)))
        errors: list[str] = []
        if pairing_token:
            try:
                await _pair_web_player(hass, pairing_token)
            except Exception as err:  # noqa: BLE001
                errors.append(f"pair: {str(err)[:120]}")

        deadline = time.monotonic() + timeout
        found = _find_ma_player(hass, client_id, name)
        while found is None and time.monotonic() < deadline:
            await asyncio.sleep(0.4)
            found = _find_ma_player(hass, client_id, name)
        player_id = (found or {}).get("player_id") or client_id
        player_name = (found or {}).get("name") or name
        # MA 认为这条会话已离线时，曝光再多次也换不来 HA 实体：卡片必须
        # 重建 Sendspin 会话，而不是继续等。把真实状态回给前端。
        available = bool((found or {}).get("available", False))
        if found is not None and not available:
            errors.append("player_offline")

        entity_id = _find_entity(hass, player_id, player_name)
        # 实体已经不在（被清理掉、HA 重启丢了登记）时 Music Assistant 里
        # expose 往往仍是 True：同值 save 报 no changes、不发事件，实体就
        # 永远补不回来。这种死角必须强制制造一次变化。
        try:
            await _expose_web_player_to_ha(
                hass, player_id, force=entity_id is None
            )
        except Exception as err:  # noqa: BLE001
            errors.append(f"expose: {str(err)[:120]}")

        hunt_deadline = time.monotonic() + 9.0
        while entity_id is None and time.monotonic() < hunt_deadline:
            await asyncio.sleep(0.4)
            entity_id = _find_entity(hass, player_id, player_name)

        connection.send_result(
            msg["id"],
            {
                "player_id": player_id,
                "name": player_name,
                "entity_id": entity_id,
                "registered": found is not None,
                "available": available,
                "errors": errors,
            },
        )

    # 命令必须先定义再注册：register 在一次里完成 pair → expose → 找实体
    websocket_api.async_register_command(hass, websocket_web_player_register)

    @websocket_api.websocket_command(
        {
            vol.Required("type"): WS_WEB_PLAYER_PRUNE,
            vol.Optional("keep"): str,
            vol.Optional("min_age"): vol.Coerce(float),
            vol.Optional("same_name_age"): vol.Coerce(float),
        }
    )
    @websocket_api.async_response
    async def websocket_web_player_prune(hass: HomeAssistant, connection, msg) -> None:
        """Remove stale browser-player entities left by old browser identities.

        每次换浏览器/清缓存都会换一个 Sendspin client id，旧的 Web 播放器实体
        会以 unavailable 状态一直挂在实体表里（web_linux、web_linux_2 …）。
        这里只清理 Music Assistant 平台、名字属于 Web 播放器、且已经长时间
        unavailable 的条目；当前在用的实体通过 keep 明确排除。
        """
        keep = str(msg.get("keep") or "").strip()
        removed, errors = await async_prune_web_players(
            hass,
            keep=keep,
            min_age_hours=float(msg.get("min_age") or 24.0),
            same_name_age_hours=float(msg.get("same_name_age") or 0.033),
        )
        scheduled = bool(hass.data.get(DOMAIN, {}).get("prune_stop"))
        connection.send_result(
            msg["id"], {"removed": removed, "errors": errors[:5], "scheduled": scheduled}
        )

    websocket_api.async_register_command(hass, websocket_web_player_prune)

    @websocket_api.websocket_command(
        {
            vol.Required("type"): WS_PLAYER_REMOVE,
            vol.Required("player_id"): str,
        }
    )
    @websocket_api.async_response
    async def websocket_player_remove(hass: HomeAssistant, connection, msg) -> None:
        """Remove one player config from Music Assistant for good."""
        mass = _ma_mass(hass)
        if mass is None:
            connection.send_error(
                msg["id"], "ma_unavailable", "Music Assistant client unavailable"
            )
            return
        player_id = str(msg.get("player_id") or "").strip()
        if not player_id:
            connection.send_error(
                msg["id"], "invalid_player_id", "player_id is required"
            )
            return
        try:
            await _remove_ma_player(hass, player_id)
        except Exception as err:  # noqa: BLE001
            connection.send_error(msg["id"], "player_remove_failed", str(err)[:160])
            return
        connection.send_result(msg["id"], {"removed": player_id})

    websocket_api.async_register_command(hass, websocket_player_remove)

    @websocket_api.websocket_command(
        {
            vol.Required("type"): WS_PLAYER_PRUNE_MA,
            vol.Optional("keep"): [str],
            vol.Optional("strikes"): int,
        }
    )
    @websocket_api.async_response
    async def websocket_player_prune_ma(hass: HomeAssistant, connection, msg) -> None:
        """Drop browser players that are gone from Music Assistant's own list.

        Music Assistant keeps every browser player it has ever seen, so a closed
        tab leaves a "Web ..." entry behind forever. Removes entries with no live
        session; `strikes` > 1 requires that many consecutive prune ticks first.
        """
        mass = _ma_mass(hass)
        if mass is None:
            connection.send_error(
                msg["id"], "ma_unavailable", "Music Assistant client unavailable"
            )
            return
        try:
            strikes = int(msg.get("strikes") or 1)
            removed, errors = await async_prune_ma_web_players(
                hass, strikes=strikes, respect_grace=strikes > 1
            )
        except Exception as err:  # noqa: BLE001
            connection.send_error(msg["id"], "player_prune_failed", str(err)[:160])
            return
        connection.send_result(
            msg["id"], {"removed": removed, "errors": errors[:5]}
        )

    websocket_api.async_register_command(hass, websocket_player_prune_ma)

    hass.http.register_view(SendspinProxyView(hass))


async def async_prune_web_players(
    hass: HomeAssistant,
    keep: str = "",
    min_age_hours: float = 24.0,
    same_name_age_hours: float = 0.033,
) -> tuple[list[str], list[str]]:
    """Drop browser-player entities whose sessions are long gone.

    只动 media_player.web_* / music_assistant，且必须处于 unavailable 或
    unknown；同名旧条目按 same_name_age（默认 2 分钟）判定，其余按 min_age
    （默认 24 小时）。实体仍可用时永远不删——那是在线会话。
    """
    from homeassistant.helpers import entity_registry as er

    keep = str(keep or "").strip()
    min_age = min(30 * 24, max(0.01, float(min_age_hours or 24.0))) * 3600
    # 同名的旧条目（同一台浏览器换过 client id、旧会话已经下线）不必等 min_age，
    # 两分钟不可用就足够判定为残留；不同名的一律仍按 min_age 处理。
    same_name_age = min(24, max(0.005, float(same_name_age_hours or 0.033))) * 3600
    keep_name = ""
    if keep:
        keep_state = hass.states.get(keep)
        keep_name = str((keep_state.attributes.get("friendly_name") if keep_state else "") or "")
    registry = er.async_get(hass)
    now = time.time()
    # 同名但仍在线的实体（同一台浏览器的新 client id）说明旧的那份是残留，
    # 不必等 min_age，按 same_name_age 即可清掉。
    live_names = set()
    for entry in registry.entities.values():
        if entry.domain != "media_player":
            continue
        if not entry.entity_id.startswith("media_player.web_"):
            continue
        st = hass.states.get(entry.entity_id)
        if st is not None and st.state not in ("unavailable", "unknown"):
            name = str(st.attributes.get("friendly_name") or "")
            if name:
                live_names.add(name)
    removed: list[str] = []
    errors: list[str] = []
    for entry in list(registry.entities.values()):
        if entry.domain != "media_player":
            continue
        if str(getattr(entry, "platform", "") or "") != "music_assistant":
            continue
        if not entry.entity_id.startswith("media_player.web_"):
            continue
        if keep and entry.entity_id == keep:
            continue
        state = hass.states.get(entry.entity_id)
        if state is None or state.state not in ("unavailable", "unknown"):
            continue
        age = now - state.last_changed.timestamp()
        if age < min_age:
            name = str(state.attributes.get("friendly_name") or "")
            same_name = bool(name) and (name == keep_name or name in live_names)
            if not (same_name and age >= same_name_age):
                continue
        try:
            remover = getattr(registry, "async_remove_entity", None) or getattr(
                registry, "async_remove", None
            )
            if remover is None:
                raise AttributeError(
                    "EntityRegistry has no remove API: "
                    + ", ".join(sorted(a for a in dir(registry) if "remov" in a))
                )
            result = remover(entry.entity_id)
            if asyncio.iscoroutine(result):
                await result
        except Exception as err:  # noqa: BLE001 - report per-entity failures
            errors.append(f"{entry.entity_id}: {type(err).__name__}: {err}")
            continue
        removed.append(entry.entity_id)
    if removed:
        _LOGGER.info("Pruned %d stale web players: %s", len(removed), removed)
    return removed, errors


async def _has_web_entity(hass: HomeAssistant, name: str) -> bool:
    """Return True when Home Assistant still has a usable entity for `name`.

    Music Assistant keeps reporting closed browser tabs as available, so
    availability alone cannot be trusted. A browser session that is really open
    owns a media_player.web_* entity that is not unavailable; a zombie tab either
    lost its entity to the stale-entity prune or left it unavailable. The entity
    state is skipped only when the entity exists but has not reported yet, which
    is the safe side.
    """
    if not name:
        return False
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    for entry in registry.entities.values():
        if entry.domain != "media_player":
            continue
        if str(getattr(entry, "platform", "") or "") != "music_assistant":
            continue
        if not entry.entity_id.startswith("media_player.web_"):
            continue
        state = hass.states.get(entry.entity_id)
        friendly = str((state.attributes.get("friendly_name") if state else "") or "")
        if not friendly:
            friendly = str(entry.name or entry.original_name or "")
        if friendly != name:
            continue
        if state is None:
            return True
        if state.state not in ("unavailable", "unknown"):
            return True
    return False


async def async_prune_ma_web_players(
    hass: HomeAssistant, strikes: int = 3, respect_grace: bool = True
) -> tuple[list[str], list[str]]:
    """Delete browser players from Music Assistant once their session is gone.

    Music Assistant keeps every browser player it has ever seen: closing a tab
    leaves a "Web ..." entry behind forever, and they pile up across browsers and
    cache resets. A browser player counts as dead when Music Assistant says it is
    unavailable, or when it sits idle without any media_player.web_* entity left
    in Home Assistant. Playing, paused, and still-registered sessions are kept.
    """
    mass = _ma_mass(hass)
    if mass is None:
        return [], []

    data = hass.data.setdefault(DOMAIN, {})
    now = time.time()
    # 刚启动时 Music Assistant 的实体普遍还是 unavailable，这一轮不判生死。
    started = float(data.setdefault("started_at", now))
    if respect_grace and now - started < PRUNE_BOOT_GRACE:
        return [], []

    seen: dict[str, int] = dict(data.get("ma_prune_strikes") or {})
    need = max(1, int(strikes or 1))
    removed: list[str] = []
    errors: list[str] = []
    tracked: set[str] = set()

    for player in list(getattr(mass.players, "players", []) or []):
        player_id = str(getattr(player, "player_id", "") or "")
        if not player_id:
            continue
        name = str(getattr(player, "name", "") or "")
        if not name.startswith("Web"):
            continue
        state = getattr(getattr(player, "state", ""), "value", getattr(player, "state", ""))
        alive = bool(getattr(player, "available", False)) and str(state) not in ("idle", "off")
        if not alive:
            alive = await _has_web_entity(hass, name)
        if alive:
            seen.pop(player_id, None)
            continue
        count = seen.get(player_id, 0) + 1
        if count < need:
            seen[player_id] = count
            tracked.add(player_id)
            continue
        try:
            await _remove_ma_player(hass, player_id)
            removed.append(player_id)
            seen.pop(player_id, None)
        except Exception as err:  # noqa: BLE001 - one bad player must not stop the rest
            errors.append(f"{player_id}: {err}"[:160])
            seen[player_id] = count
            tracked.add(player_id)

    for stale in list(seen):
        if stale not in tracked:
            seen.pop(stale, None)
    data["ma_prune_strikes"] = seen
    return removed, errors
