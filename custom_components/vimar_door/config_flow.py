"""Config flow for the Vimar VIEW Door integration."""

from __future__ import annotations

import functools
import logging
from pathlib import Path
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    VimarClient,
    VimarError,
    choose_door_channel,
    default_door_channel_for_model,
    default_door_channel_for_version,
    normalize_scheme,
)
from .bootstrap import BootstrapError, BootstrapResult, bootstrap, new_client_id
from .const import (
    AUTO_DOOR_CHANNEL,
    BRIDGE_MODE_EMBEDDED,
    BRIDGE_MODE_EXTERNAL,
    CONF_AUTH_CODE,
    CONF_BRIDGE_MODE,
    CONF_DOOR_CHANNEL,
    CONF_EMAIL,
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_RELAY_VIDEO_SESSION,
    CONF_SCHEME,
    CONF_STREAM_PORT,
    CONF_STREAM_URL,
    CONF_TWO_WAY,
    DEFAULT_DOOR_CHANNEL,
    DEFAULT_HTTPS_PORT,
    DEFAULT_PORT,
    DEFAULT_RTSP_PORT,
    DEFAULT_STREAM_URL,
    DOOR_CHANNEL,
    DOMAIN,
    SCHEME_HTTP,
    SCHEME_HTTPS,
    STREAM_PORT_MAX,
    STREAM_PORT_MIN,
)
from .ports import stream_url as bridge_stream_url

_LOGGER = logging.getLogger(__name__)

CLOUD_ACCOUNT_FILE = "cloud-account.json"
STREAM_CREDENTIALS_FILE = "stream_credentials.json"
ERROR_MAP = {
    "sso_auth_failed": "invalid_auth",
    "qv_login_failed": "invalid_auth",
    "sso_form_changed": "cloud_error",
    "sso_login_page": "cloud_error",
    "sso_empty_credentials": "cloud_error",
    "sso_failed": "cloud_error",
    "cloud_failed": "cloud_error",
    "device_list_failed": "cloud_error",
    "device_token_failed": "cloud_error",
    "invalid_device_token": "cloud_error",
    "invalid_cloud_response": "cloud_error",
    "no_devices": "no_devices",
    "multiple_devices": "multiple_devices",
    "device_not_found": "multiple_devices",
    "missing_input": "invalid_input",
    "invalid_client": "cloud_error",
}


def _normalize_host(value: str) -> str:
    """Accept a host, URL-like input, or a copied http(s) address."""
    host = value.strip()
    for prefix in ("http://", "https://"):
        if host.startswith(prefix):
            host = host[len(prefix) :]
    return host.split("/", 1)[0].strip()


def _auto_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    """Build the one-step email/password/IP form."""
    values = defaults or {}
    return vol.Schema(
        {
            vol.Required(
                CONF_EMAIL, default=values.get(CONF_EMAIL, "")
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL)),
            vol.Required(
                CONF_PASSWORD, default=values.get(CONF_PASSWORD, "")
            ): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
            vol.Required(
                CONF_HOST, default=values.get(CONF_HOST, "")
            ): TextSelector(),
            vol.Optional(
                CONF_NAME, default=values.get(CONF_NAME, "")
            ): TextSelector(),
            vol.Optional(
                CONF_TWO_WAY, default=values.get(CONF_TWO_WAY, False)
            ): BooleanSelector(),
        }
    )


def _scheme_selector() -> vol.In:
    """Return the local CGI protocol selector."""
    return vol.In({SCHEME_HTTPS: "HTTPS", SCHEME_HTTP: "HTTP"})


def _door_channel_selector() -> vol.In:
    """Return the door-station channel selector (auto or explicit 0/1)."""
    return vol.In(
        {
            str(AUTO_DOOR_CHANNEL): "Auto-detect",
            "0": "Channel 0",
            "1": "Channel 1",
        }
    )


def _door_channel_default(value: object) -> str:
    """Return the form string for a stored door-channel value."""
    return str(_coerce_door_channel(value, default=AUTO_DOOR_CHANNEL))


async def _async_detect_door_channel(
    hass,
    host: str,
    port: int,
    auth_code: str,
    scheme: str,
) -> int | None:
    """Read-only attachInfo probe for the door-station channel."""
    client = VimarClient(
        async_get_clientsession(hass),
        host,
        auth_code,
        int(port),
        scheme,
    )
    try:
        selected = choose_door_channel(await client.async_attach_channels())
    except Exception:  # noqa: BLE001 - detection falls back to firmware/model
        selected = None
    if selected is None:
        try:
            version = await client.async_product_version()
            selected = default_door_channel_for_version(version)
        except Exception:  # noqa: BLE001
            selected = None
    return selected


def _coerce_door_channel(value: object, default: int = DEFAULT_DOOR_CHANNEL) -> int:
    try:
        channel = int(value)
    except (TypeError, ValueError):
        return default
    if channel in (AUTO_DOOR_CHANNEL, 0, 1):
        return channel
    return default


def _embedded_options_schema(defaults: dict[str, Any]) -> vol.Schema:
    """Build the managed-bridge options form.

    The stream URL is derived from the port, so it is not asked for here.
    """
    return vol.Schema(
        {
            vol.Required(
                CONF_HOST, default=defaults.get(CONF_HOST, "")
            ): TextSelector(),
            vol.Required(
                CONF_SCHEME,
                default=normalize_scheme(defaults.get(CONF_SCHEME)),
            ): _scheme_selector(),
            vol.Required(
                CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)
            ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            vol.Required(
                CONF_AUTH_CODE, default=defaults.get(CONF_AUTH_CODE, "")
            ): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
            vol.Required(
                CONF_NAME, default=defaults.get(CONF_NAME, "")
            ): TextSelector(),
            vol.Required(
                CONF_DOOR_CHANNEL,
                default=_door_channel_default(
                    defaults.get(CONF_DOOR_CHANNEL, DOOR_CHANNEL)
                ),
            ): _door_channel_selector(),
            vol.Required(
                CONF_RELAY_VIDEO_SESSION,
                default=defaults.get(CONF_RELAY_VIDEO_SESSION, False),
            ): BooleanSelector(),
            vol.Required(
                CONF_STREAM_PORT,
                default=defaults.get(CONF_STREAM_PORT, DEFAULT_RTSP_PORT),
            ): vol.All(
                vol.Coerce(int),
                vol.Range(min=STREAM_PORT_MIN, max=STREAM_PORT_MAX),
            ),
            vol.Required(
                CONF_TWO_WAY, default=defaults.get(CONF_TWO_WAY, False)
            ): BooleanSelector(),
        }
    )


def _is_embedded(config: dict[str, Any]) -> bool:
    """True when the entry uses the managed bridge."""
    return config.get(CONF_BRIDGE_MODE, BRIDGE_MODE_EMBEDDED) != (
        BRIDGE_MODE_EXTERNAL
    )


def _manual_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    """Build the legacy external-bridge form."""
    values = defaults or {}
    return vol.Schema(
        {
            vol.Required(
                CONF_HOST, default=values.get(CONF_HOST, "")
            ): TextSelector(),
            vol.Required(
                CONF_SCHEME,
                default=normalize_scheme(values.get(CONF_SCHEME)),
            ): _scheme_selector(),
            vol.Required(
                CONF_PORT, default=values.get(CONF_PORT, DEFAULT_PORT)
            ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            vol.Required(
                CONF_AUTH_CODE, default=values.get(CONF_AUTH_CODE, "")
            ): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
            vol.Required(
                CONF_NAME, default=values.get(CONF_NAME, "")
            ): TextSelector(),
            vol.Required(
                CONF_DOOR_CHANNEL,
                default=_door_channel_default(
                    values.get(CONF_DOOR_CHANNEL, DOOR_CHANNEL)
                ),
            ): _door_channel_selector(),
            vol.Required(
                CONF_RELAY_VIDEO_SESSION,
                default=values.get(CONF_RELAY_VIDEO_SESSION, False),
            ): BooleanSelector(),
            vol.Required(
                CONF_STREAM_URL,
                default=values.get(CONF_STREAM_URL, DEFAULT_STREAM_URL),
            ): TextSelector(),
            vol.Required(
                CONF_TWO_WAY, default=values.get(CONF_TWO_WAY, False)
            ): BooleanSelector(),
        }
    )


async def _async_probe_endpoint(
    hass,
    host: str,
    port: int,
    auth_code: str,
    scheme: str,
) -> tuple[str | None, str]:
    """Validate one local CGI endpoint; return (error key or None, detail)."""
    client = VimarClient(
        async_get_clientsession(hass),
        host,
        auth_code,
        int(port),
        scheme,
    )
    try:
        await client.async_validate()
    except VimarError as err:
        if err.code in ("401", "-1"):
            return "invalid_auth", f"device error {err.code}"
        if err.code == "invalid-xml":
            return "cannot_connect", "non-XML response"
        return "device_error", f"device error {err.code}"
    except (aiohttp.ClientError, TimeoutError, OSError) as err:
        return "cannot_connect", f"{type(err).__name__}: {err}"
    return None, ""


async def _async_validate_device(
    hass,
    host: str,
    port: int,
    auth_code: str,
    two_way: bool,
    stream_url: str,
    scheme: str = SCHEME_HTTP,
) -> dict[str, str]:
    """Validate the local device and the two-way-audio prerequisites."""
    if not host:
        return {"base": "invalid_host"}
    if not auth_code.strip():
        return {"base": "invalid_auth"}
    if not stream_url:
        return {CONF_STREAM_URL: "invalid_stream_url"}
    if two_way and not stream_url.startswith(("rtsp://", "rtsps://")):
        return {CONF_STREAM_URL: "two_way_requires_rtsp"}

    scheme = normalize_scheme(scheme)
    error, detail = await _async_probe_endpoint(
        hass, host, port, auth_code, scheme
    )
    if error is not None:
        if error == "cannot_connect":
            _LOGGER.warning(
                "Cannot reach Vimar doorbell at %s://%s:%s: %s",
                scheme,
                host,
                port,
                detail,
            )
        return {"base": error}
    return {}


async def _async_detect_device(
    hass,
    host: str,
    auth_code: str,
    two_way: bool,
    stream_url: str,
) -> tuple[dict[str, str], str, int]:
    """Detect whether the doorbell serves the CGI over HTTPS or HTTP.

    HTTPS on 443 is preferred because newer models only expose the local API
    there; older models keep working through the HTTP on 80 fallback.
    """
    if not host:
        return {"base": "invalid_host"}, SCHEME_HTTP, DEFAULT_PORT
    if not auth_code.strip():
        return {"base": "invalid_auth"}, SCHEME_HTTP, DEFAULT_PORT
    if not stream_url:
        return (
            {CONF_STREAM_URL: "invalid_stream_url"},
            SCHEME_HTTP,
            DEFAULT_PORT,
        )
    if two_way and not stream_url.startswith(("rtsp://", "rtsps://")):
        return (
            {CONF_STREAM_URL: "two_way_requires_rtsp"},
            SCHEME_HTTP,
            DEFAULT_PORT,
        )

    failures: list[str] = []
    for scheme, port in (
        (SCHEME_HTTPS, DEFAULT_HTTPS_PORT),
        (SCHEME_HTTP, DEFAULT_PORT),
    ):
        error, detail = await _async_probe_endpoint(
            hass, host, port, auth_code, scheme
        )
        if error is None:
            _LOGGER.info(
                "Vimar doorbell at %s uses %s on port %s",
                host,
                scheme,
                port,
            )
            return {}, scheme, port
        _LOGGER.debug(
            "Vimar probe %s://%s:%s failed: %s",
            scheme,
            host,
            port,
            detail,
        )
        failures.append(f"{scheme}://{host}:{port} ({detail})")
        if error in ("invalid_auth", "device_error"):
            return {"base": error}, scheme, port

    _LOGGER.warning(
        "Cannot reach Vimar doorbell at %s: %s",
        host,
        "; ".join(failures),
    )
    return {"base": "cannot_connect"}, SCHEME_HTTP, DEFAULT_PORT


def _paths(hass) -> tuple[str, str]:
    base = Path(hass.config.path("vimar_door"))
    return (
        str(base / CLOUD_ACCOUNT_FILE),
        str(base / STREAM_CREDENTIALS_FILE),
    )


class VimarDoorConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a one-step Vimar account setup."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for Vimar email/password and the doorbell IP."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = _normalize_host(user_input[CONF_HOST])
            email = user_input[CONF_EMAIL].strip()
            password = user_input[CONF_PASSWORD]
            name = user_input.get(CONF_NAME, "").strip()
            two_way = bool(user_input.get(CONF_TWO_WAY, False))
            if not host:
                errors["base"] = "invalid_host"
            elif not email or not password:
                errors["base"] = "invalid_auth"
            else:
                client_id = new_client_id()
                cloud_path, credentials_path = _paths(self.hass)
                try:
                    result: BootstrapResult = (
                        await self.hass.async_add_executor_job(
                            functools.partial(
                                bootstrap,
                                email,
                                password,
                                host,
                                client_id,
                                cloud_path=cloud_path,
                                credentials_path=credentials_path,
                            )
                        )
                    )
                except BootstrapError as err:
                    errors["base"] = ERROR_MAP.get(err.code, "cloud_error")
                except Exception:  # noqa: BLE001 - don't expose request details
                    errors["base"] = "cloud_error"
                else:
                    resolved_name = (
                        name
                        or result.device_name.strip()
                        or host
                    )
                    errors, scheme, port = await _async_detect_device(
                        self.hass,
                        host,
                        result.auth_code,
                        two_way,
                        DEFAULT_STREAM_URL,
                    )
                    if not errors:
                        detected_channel = await _async_detect_door_channel(
                            self.hass,
                            host,
                            port,
                            result.auth_code,
                            scheme,
                        )
                        if detected_channel is None:
                            detected_channel = default_door_channel_for_model(
                                result.model
                            )
                        await self.async_set_unique_id(f"{host}:{port}")
                        self._abort_if_unique_id_configured()
                        data = {
                            CONF_HOST: host,
                            CONF_PORT: port,
                            CONF_SCHEME: scheme,
                            CONF_STREAM_PORT: DEFAULT_RTSP_PORT,
                            CONF_AUTH_CODE: result.auth_code,
                            CONF_NAME: resolved_name,
                            CONF_DOOR_CHANNEL: detected_channel,
                            CONF_RELAY_VIDEO_SESSION: True,
                            CONF_STREAM_URL: DEFAULT_STREAM_URL,
                            CONF_TWO_WAY: two_way,
                            CONF_BRIDGE_MODE: BRIDGE_MODE_EMBEDDED,
                        }
                        return self.async_create_entry(
                            title=resolved_name,
                            data=data,
                        )

        return self.async_show_form(
            step_id="user",
            data_schema=_auto_schema(user_input),
            errors=errors,
        )

    @staticmethod
    def async_get_options_flow(config_entry) -> OptionsFlow:
        """Return the options flow."""
        return VimarDoorOptionsFlow()


class VimarDoorOptionsFlow(OptionsFlow):
    """Edit the settings without re-running the cloud bootstrap."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit the settings."""
        current = {**self.config_entry.data, **self.config_entry.options}
        embedded = _is_embedded(current)
        errors: dict[str, str] = {}
        if user_input is not None:
            host = _normalize_host(user_input[CONF_HOST])
            two_way = bool(user_input[CONF_TWO_WAY])
            scheme = normalize_scheme(
                user_input.get(
                    CONF_SCHEME, current.get(CONF_SCHEME, SCHEME_HTTP)
                )
            )
            stream_port: int | None = None
            if embedded:
                try:
                    stream_port = int(user_input[CONF_STREAM_PORT])
                except (TypeError, ValueError):
                    stream_port = DEFAULT_RTSP_PORT
                stream_url = bridge_stream_url(stream_port)
            else:
                stream_url = str(user_input[CONF_STREAM_URL]).strip()
            errors = await _async_validate_device(
                self.hass,
                host,
                int(user_input[CONF_PORT]),
                user_input[CONF_AUTH_CODE],
                two_way,
                stream_url,
                scheme,
            )
            if not errors:
                door_channel = _coerce_door_channel(
                    user_input.get(
                        CONF_DOOR_CHANNEL,
                        current.get(CONF_DOOR_CHANNEL, DOOR_CHANNEL),
                    ),
                    default=DOOR_CHANNEL,
                )
                if door_channel == AUTO_DOOR_CHANNEL:
                    detected_channel = await _async_detect_door_channel(
                        self.hass,
                        host,
                        int(user_input[CONF_PORT]),
                        user_input[CONF_AUTH_CODE],
                        scheme,
                    )
                    if detected_channel is not None:
                        door_channel = detected_channel
                data = {
                    **user_input,
                    CONF_HOST: host,
                    CONF_SCHEME: scheme,
                    CONF_NAME: user_input[CONF_NAME].strip() or host,
                    CONF_DOOR_CHANNEL: door_channel,
                    CONF_RELAY_VIDEO_SESSION: bool(
                        user_input.get(
                            CONF_RELAY_VIDEO_SESSION,
                            current.get(CONF_RELAY_VIDEO_SESSION, False),
                        )
                    ),
                    CONF_STREAM_URL: stream_url,
                }
                if stream_port is not None:
                    data[CONF_STREAM_PORT] = stream_port
                return self.async_create_entry(title="", data=data)

        defaults = {**current, **(user_input or {})}
        defaults[CONF_SCHEME] = normalize_scheme(
            defaults.get(CONF_SCHEME)
        )
        if CONF_DOOR_CHANNEL not in defaults:
            defaults[CONF_DOOR_CHANNEL] = (
                current[CONF_DOOR_CHANNEL]
                if CONF_DOOR_CHANNEL in current
                else DOOR_CHANNEL
            )
        else:
            defaults[CONF_DOOR_CHANNEL] = _coerce_door_channel(
                defaults[CONF_DOOR_CHANNEL],
                default=(
                    current[CONF_DOOR_CHANNEL]
                    if CONF_DOOR_CHANNEL in current
                    else DOOR_CHANNEL
                ),
            )
        defaults[CONF_RELAY_VIDEO_SESSION] = bool(
            defaults.get(CONF_RELAY_VIDEO_SESSION, False)
        )
        return self.async_show_form(
            step_id="init",
            data_schema=(
                _embedded_options_schema(defaults)
                if embedded
                else _manual_schema(defaults)
            ),
            errors=errors,
        )
