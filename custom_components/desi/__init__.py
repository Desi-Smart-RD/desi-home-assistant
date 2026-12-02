"""The Desi Smart Integration."""

import asyncio
import logging
import time

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .config_flow import DesiOauth2Implementation
from .const import (
    AUTH_URI,
    DISCONNECT_MAX_ATTEMPTS,
    DISCONNECT_RETRY_DELAY,
    DISCONNECT_TIMEOUT,
    DOMAIN,
    FULLFILMENT_API_URI,
    PUBLIC_ID,
    TOKEN_REFRESH_MARGIN,
    TOKEN_URI,
)
from .coordinator import DesiDataUpdateCoordinator
from .gateway import DesiGateway

_LOGGER = logging.getLogger(__name__)


PLATFORMS: list[Platform] = [
    Platform.LOCK,
    Platform.ALARM_CONTROL_PANEL,
    Platform.SWITCH,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """OAuth provider implementation."""

    implementation = DesiOauth2Implementation(
        hass,
        DOMAIN,
        PUBLIC_ID,
        AUTH_URI,
        TOKEN_URI,
    )

    config_entry_oauth2_flow.async_register_implementation(
        hass,
        DOMAIN,
        implementation,
    )

    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a config entry."""
    hass.data.setdefault(DOMAIN, {})

    try:
        implementation = (
            await config_entry_oauth2_flow.async_get_config_entry_implementation(
                hass, entry
            )
        )
    except Exception as err:
        _LOGGER.warning("Implementation not ready yet, will retry: %s", err)
        raise ConfigEntryNotReady from err

    session = config_entry_oauth2_flow.OAuth2Session(hass, entry, implementation)

    try:
        await session.async_ensure_token_valid()
    except aiohttp.ClientResponseError as err:
        if err.status == 401:
            _LOGGER.error(
                "Authentication failed. Please re-authenticate the integration."
            )
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="auth_failed",
            ) from err
        if err.status == 429:
            _LOGGER.warning("Token refresh rate limit hit. Retrying later.")
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="rate_limit_exceeded",
            ) from err
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="unexpected_error",
        ) from err
    except Exception as err:
        _LOGGER.error("Unexpected error ensuring token valid: %s", err)
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="unexpected_error",
        ) from err

    coordinator = DesiDataUpdateCoordinator(hass, session, entry)

    await coordinator.async_config_entry_first_refresh()

    _LOGGER.debug("Initializing Gateway class...")
    gateway = DesiGateway(hass, session, entry)

    hass.data[DOMAIN][entry.entry_id] = {
        "session": session,
        "gateway": gateway,
        "coordinator": coordinator,
    }

    try:
        entry.async_create_background_task(hass, gateway.start_listen(), "desi_ws_loop")
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        raise

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        data = hass.data[DOMAIN].pop(entry.entry_id, None)
        if data and (gateway := data.get("gateway")):
            try:
                await gateway.async_disconnect()
            except Exception:
                _LOGGER.exception("Error while disconnecting gateway")

    return unload_ok


async def _try_disconnect(
    http: aiohttp.ClientSession, url: str, access_token: str
) -> bool | None:
    """Send a disconnect request to the server."""
    try:
        async with http.post(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=aiohttp.ClientTimeout(total=DISCONNECT_TIMEOUT),
        ) as resp:
            if resp.status < 400:
                _LOGGER.info("Disconnect request succeeded (status %s)", resp.status)
                return True
            _LOGGER.warning("Disconnect request failed with status %s", resp.status)
            return None if resp.status >= 500 else False
    except (aiohttp.ClientError, TimeoutError) as err:
        _LOGGER.warning("Disconnect request failed: %s", err)
        return None


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Notify the server when a config entry is removed."""

    url = f"{FULLFILMENT_API_URI}/disconnect-user"
    http = async_get_clientsession(hass)
    token_data = dict(entry.data.get("token") or {})

    # Refresh the token first if it is expired or about to expire.
    if token_data.get("expires_at", 0) - time.time() < TOKEN_REFRESH_MARGIN:
        _LOGGER.debug(
            "Access token is expired or expiring, refreshing before disconnect"
        )
        try:
            implementation = (
                await config_entry_oauth2_flow.async_get_config_entry_implementation(
                    hass, entry
                )
            )

            token_data = await implementation.async_refresh_token(token_data)

        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Token refresh failed, falling back to stored token: %s", err
            )

    access_token = token_data.get("access_token")
    if not access_token:
        _LOGGER.warning("No access token available, unable to notify server")
        return
    for attempt in range(DISCONNECT_MAX_ATTEMPTS):
        result = await _try_disconnect(http=http, url=url, access_token=access_token)
        if result is True:
            _LOGGER.debug("Server notified of disconnect")
            return
        if result is False:
            break
        if attempt < DISCONNECT_MAX_ATTEMPTS - 1:
            await asyncio.sleep(DISCONNECT_RETRY_DELAY * (attempt + 1))

    _LOGGER.warning(
        "Could not notify server of disconnect, relying on server-side cleanup"
    )
