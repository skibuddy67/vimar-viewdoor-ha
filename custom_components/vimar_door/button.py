"""Door relay buttons for a Vimar VIEW Door station."""

from __future__ import annotations

import asyncio
import logging

import aiohttp
from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import VimarClient, VimarError, configuration_url
from .const import (
    CONF_NAME,
    CONF_RELAY_VIDEO_SESSION,
    DOMAIN,
    PORT_OFFSET_STATUS,
)

_LOGGER = logging.getLogger(__name__)
BRIDGE_PREPARE_TIMEOUT = 15.0
BRIDGE_RELEASE_TIMEOUT = 15.0

# The pedestrian gate is relay 2 on the IDS9457W; relay 1 is the other output.
RELAY_2 = 2
RELAY_1 = 1


class RelayGuard:
    """Reject overlapping relay workflows for one config entry."""

    def __init__(self) -> None:
        """Initialize idle state."""
        self.busy = False


def relay_control_base(hass: HomeAssistant, entry_id: str, config: dict) -> str | None:
    """Return the managed bridge control URL only when the feature is on.

    Existing/legacy entries never stored the relay session option, so they
    keep the original direct relay behaviour until it is explicitly enabled.
    """
    if not bool(config.get(CONF_RELAY_VIDEO_SESSION, False)):
        return None
    store = hass.data.get(DOMAIN, {})
    runtime_port = store.get(f"stream_port:{entry_id}")
    if isinstance(runtime_port, int) and f"bridge:{entry_id}" in store:
        return f"http://127.0.0.1:{runtime_port + PORT_OFFSET_STATUS}"
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the relay buttons."""
    config = {**entry.data, **entry.options}
    client: VimarClient = hass.data[DOMAIN][entry.entry_id]
    base_name = config[CONF_NAME]
    guard = hass.data[DOMAIN].setdefault(
        f"relay_guard:{entry.entry_id}", RelayGuard()
    )
    control_base = relay_control_base(hass, entry.entry_id, config)
    async_add_entities(
        [
            VimarDoorButton(
                entry,
                client,
                guard,
                control_base,
                locknumber=RELAY_2,
                name=f"{base_name} (relay 2)",
                icon="mdi:gate",
            ),
            VimarDoorButton(
                entry,
                client,
                guard,
                control_base,
                locknumber=RELAY_1,
                name=f"{base_name} (relay 1)",
                icon="mdi:door-closed-lock",
            ),
        ]
    )


class VimarDoorButton(ButtonEntity):
    """Fire one physical door relay."""

    _attr_has_entity_name = False
    _attr_should_poll = False

    def __init__(
        self,
        entry: ConfigEntry,
        client: VimarClient,
        guard: RelayGuard,
        control_base: str | None,
        *,
        locknumber: int,
        name: str,
        icon: str,
    ) -> None:
        """Initialize the button."""
        config = {**entry.data, **entry.options}
        self._client = client
        self._guard = guard
        self._control_base = control_base
        self._locknumber = locknumber
        self._attr_name = name
        self._attr_icon = icon
        self._attr_unique_id = f"{entry.entry_id}_relay_{locknumber}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=config[CONF_NAME],
            manufacturer="Vimar",
            model="VIEW Door (Qualvision)",
            configuration_url=configuration_url(config),
        )

    async def _post_bridge(
        self, path: str, timeout: float
    ) -> dict[str, object] | None:
        """Call a managed bridge control endpoint; failures are best-effort."""
        if not self._control_base:
            return None
        session = async_get_clientsession(self.hass)
        url = f"{self._control_base}{path}"
        try:
            async with asyncio.timeout(timeout):
                async with session.post(url) as response:
                    try:
                        payload = await response.json(content_type=None)
                    except Exception:  # noqa: BLE001
                        payload = None
                    if isinstance(payload, dict):
                        return payload
                    return None
        except Exception as err:  # noqa: BLE001 - never block the relay
            _LOGGER.debug("Bridge relay control %s failed: %s", path, err)
            return None

    async def async_press(self) -> None:
        """Prepare the video session, fire the relay once, then release it."""
        if self._guard.busy:
            raise HomeAssistantError(
                "Another door relay command is already in progress"
            )
        self._guard.busy = True
        try:
            prepared = None
            if self._control_base:
                prepared = await self._post_bridge(
                    "/prepare-relay", BRIDGE_PREPARE_TIMEOUT
                )
            if prepared is None or not prepared.get("ok"):
                if self._control_base:
                    _LOGGER.debug(
                        "Bridge relay session preparation unavailable for relay %s: %s",
                        self._locknumber,
                        prepared,
                    )
            try:
                await self._client.async_open_door(self._locknumber)
            except VimarError as err:
                raise HomeAssistantError(
                    f"Door relay {self._locknumber} failed (device error {err.code})"
                ) from err
            except (aiohttp.ClientError, TimeoutError, OSError) as err:
                raise HomeAssistantError(
                    f"Door relay {self._locknumber} failed: {err}"
                ) from err
            finally:
                if self._control_base:
                    released = await self._post_bridge(
                        "/release-after-relay", BRIDGE_RELEASE_TIMEOUT
                    )
                    if released is None or not released.get("ok"):
                        _LOGGER.debug(
                            "Bridge relay session release failed for relay %s: %s",
                            self._locknumber,
                            released,
                        )
        finally:
            self._guard.busy = False
