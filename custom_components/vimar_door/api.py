"""Minimal async client for the Vimar / Qualvision local `/tdkcgi` endpoint."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import deque
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Final
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import aiohttp

from .const import (
    AUTO_DOOR_CHANNEL,
    CONF_DOOR_CHANNEL,
    CONF_HOST,
    CONF_PORT,
    CONF_SCHEME,
    DEFAULT_DOOR_CHANNEL,
    DEFAULT_HTTPS_PORT,
    DEFAULT_PORT,
    DEFAULT_SCHEME,
    DOOR_CHANNEL,
    SCHEME_HTTP,
    SCHEME_HTTPS,
)

DEFAULT_USERNAME: Final = "adminapp2"
REQUEST_TIMEOUT: Final = 10
_HEX_64 = re.compile(r"[0-9a-fA-F]{64}")


def normalize_scheme(value: object) -> str:
    """Return a supported URL scheme, defaulting to plain HTTP for legacy entries."""
    if isinstance(value, str):
        scheme = value.strip().lower()
        if scheme in (SCHEME_HTTP, SCHEME_HTTPS):
            return scheme
    return DEFAULT_SCHEME


def resolve_endpoint(config: Mapping[str, Any]) -> tuple[str, int]:
    """Return the configured (scheme, port), preserving old HTTP-only entries."""
    scheme = normalize_scheme(config.get(CONF_SCHEME))
    default_port = (
        DEFAULT_HTTPS_PORT if scheme == SCHEME_HTTPS else DEFAULT_PORT
    )
    try:
        port = int(config.get(CONF_PORT) or default_port)
    except (TypeError, ValueError):
        port = default_port
    if not 1 <= port <= 65535:
        port = default_port
    return scheme, port


def configuration_url(config: Mapping[str, Any]) -> str:
    """Return the device web URL for the configured local endpoint."""
    scheme, port = resolve_endpoint(config)
    host = config[CONF_HOST]
    default_port = (
        DEFAULT_HTTPS_PORT if scheme == SCHEME_HTTPS else DEFAULT_PORT
    )
    if port == default_port:
        return f"{scheme}://{host}/"
    return f"{scheme}://{host}:{port}/"


class VimarError(Exception):
    """The device answered with an error (or an unparseable response)."""

    def __init__(self, code: str, raw: str | None = None) -> None:
        """Initialize the error."""
        self.code = code
        self.raw = raw
        super().__init__(f"device error {code}")


def encode_device_password(code: str) -> str:
    """Encode a label code or an already-hashed out-auth-code.

    The app sends the 64-hex cloud `out-auth-code` verbatim with
    `passwordencode=1`; shorter sticker codes are SHA-256 hashed first.
    """
    code = code.strip()
    if _HEX_64.fullmatch(code):
        return code.lower()
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def build_envelope(password: str, command: str, content: str = "") -> bytes:
    """Build the XML envelope used by `/tdkcgi`."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<envelope><header><security>username</security>"
        f"<username>{DEFAULT_USERNAME}</username>"
        f"<password>{escape(password)}</password>"
        "<passwordencode>1</passwordencode></header>"
        f"<body><command>{escape(command)}</command>"
        f"<content>{content}</content></body></envelope>"
    ).encode("utf-8")


def build_json_envelope(
    password: str, command: str, content: dict[str, Any] | None = None
) -> bytes:
    """Build the JSON envelope accepted by newer firmware on `/tdkcgi`."""
    body: dict[str, Any] = {"command": command}
    if content is not None:
        body["content"] = content
    payload = {
        "body": body,
        "header": {
            "security": "username",
            "username": DEFAULT_USERNAME,
            "password": password,
            "passwordencode": 1,
        },
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _local_name(tag: str) -> str:
    """Return a lowercase tag name without any XML namespace."""
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(node: ET.Element, name: str) -> str | None:
    """Return the text of the first direct child with the given local name."""
    wanted = name.lower()
    for child in node:
        if _local_name(child.tag) == wanted:
            return (child.text or "").strip()
    return None


def _first_descendant_text(node: ET.Element, name: str) -> str | None:
    """Return the text of the first descendant with the given local name."""
    wanted = name.lower()
    for child in node.iter():
        if child is node:
            continue
        if _local_name(child.tag) == wanted:
            return (child.text or "").strip()
    return None


def parse_attach_channels(
    source: ET.Element | str | bytes,
) -> list[dict[str, Any]]:
    """Parse the channel/lock tree from a `get.device.attachInfo` reply.

    Firmware differs in the exact tag spelling and nesting (for example
    `<channellist>` vs `<channelList>` and `<lockinfo><num>` vs
    `<lockinfo><lock><num>`), so only local tag names are matched.
    """
    if isinstance(source, (str, bytes)):
        try:
            root = ET.fromstring(source)
        except ET.ParseError:
            return []
    else:
        root = source

    channels: list[dict[str, Any]] = []
    for node in root.iter():
        if _local_name(node.tag) != "channel":
            continue
        raw_num = _child_text(node, "num")
        if raw_num is None:
            continue
        try:
            channel_num = int(raw_num)
        except ValueError:
            continue
        locks: list[int] = []
        enabled_locks: list[int] = []
        for lock_info in node.iter():
            if _local_name(lock_info.tag) != "lockinfo":
                continue
            raw_lock = _child_text(lock_info, "num")
            if raw_lock is None:
                raw_lock = _first_descendant_text(lock_info, "num")
            if raw_lock is None:
                continue
            try:
                lock_num = int(raw_lock)
            except ValueError:
                continue
            if lock_num not in locks:
                locks.append(lock_num)
            raw_enable = _child_text(lock_info, "enable")
            if raw_enable is None:
                raw_enable = _first_descendant_text(lock_info, "enable")
            if raw_enable in (None, "", "1", "true", "True"):
                if lock_num not in enabled_locks:
                    enabled_locks.append(lock_num)
        channels.append(
            {
                "channel": channel_num,
                "locks": locks,
                "enabled_locks": enabled_locks,
            }
        )
    return channels


def choose_door_channel(
    channels: list[dict[str, Any]],
) -> int | None:
    """Choose the door-station channel from parsed attachInfo entries."""
    if not channels:
        return None
    for entry in channels:
        if entry.get("enabled_locks"):
            return int(entry["channel"])
    for entry in channels:
        if entry.get("locks"):
            return int(entry["channel"])
    return int(channels[0]["channel"])


def default_door_channel_for_model(model: object) -> int:
    """Return the conservative channel fallback for a known model name."""
    text = str(model or "").strip().upper()
    # The older IDS9457W uses channel 0; newer K42955/IDS9457AW and related
    # Qualvision firmware default to the protocol's channel 1.
    if "IDS9457W" in text and "IDS9457AW" not in text:
        return DOOR_CHANNEL
    return DEFAULT_DOOR_CHANNEL


def default_door_channel_for_version(version: object) -> int | None:
    """Return the known channel for a firmware revision, if recognised."""
    text = str(version or "").strip().upper()
    if not text:
        return None
    # K42955 / IDS9457AW firmware families (V100.* and V401R001B030).
    if text.startswith("V100.") or text.startswith("V100R"):
        return DEFAULT_DOOR_CHANNEL
    if text.startswith("V401R001B030"):
        return DEFAULT_DOOR_CHANNEL
    # Older IDS9457W firmware.
    if text.startswith("V401R001B002"):
        return DOOR_CHANNEL
    return None


def door_channel_settings(
    config: Mapping[str, Any],
) -> tuple[int | None, int]:
    """Return (door_channel, fallback) for a stored config entry.

    Config entries created before the channel option existed have no key and
    keep the exact legacy channel 0 without an extra probe. An explicit
    auto-detect value probes read-only and falls back to channel 0.
    """
    raw = config.get(CONF_DOOR_CHANNEL)
    if raw is None:
        return DOOR_CHANNEL, DOOR_CHANNEL
    try:
        channel = int(raw)
    except (TypeError, ValueError):
        channel = DOOR_CHANNEL
    if channel == AUTO_DOOR_CHANNEL or channel < 0:
        return None, DOOR_CHANNEL
    return channel, DOOR_CHANNEL


def parse_error(root: ET.Element) -> str:
    """Return the `<error>` code, or `""` for success/no error element."""
    element = root.find(".//error")
    if element is None:
        return ""
    return (element.text or "").strip()


class VimarClient:
    """Talk to one doorbell over the LAN CGI API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        auth_code: str,
        port: int = DEFAULT_PORT,
        scheme: str = DEFAULT_SCHEME,
        timeout: float = REQUEST_TIMEOUT,
        door_channel: int | None = None,
        fallback_channel: int = DOOR_CHANNEL,
    ) -> None:
        """Initialize the client."""
        self._session = session
        self._host = host
        self._port = int(port)
        self._scheme = normalize_scheme(scheme)
        self._url = f"{self._scheme}://{self._host}:{self._port}/tdkcgi"
        self._password = encode_device_password(auth_code)
        self._timeout = float(timeout)
        self._relay_history: deque[dict[str, Any]] = deque(maxlen=10)
        self._door_channel: int | None = None
        if door_channel is not None:
            try:
                parsed_channel = int(door_channel)
            except (TypeError, ValueError):
                parsed_channel = -1
            if parsed_channel >= 0:
                self._door_channel = parsed_channel
        try:
            fallback = int(fallback_channel)
        except (TypeError, ValueError):
            fallback = DOOR_CHANNEL
        self._fallback_channel = fallback if fallback >= 0 else DOOR_CHANNEL

    @property
    def url(self) -> str:
        """Return the local CGI URL used by this client."""
        return self._url

    @property
    def relay_history(self) -> list[dict[str, Any]]:
        """Return the most recent relay attempts (oldest first)."""
        return list(self._relay_history)

    @property
    def door_channel(self) -> int | None:
        """Return the resolved/configured door-station channel, if known."""
        return self._door_channel

    async def async_attach_channels(self) -> list[dict[str, Any]]:
        """Read the device channel/lock tree without changing device state."""
        root = await self._post("get.device.attachInfo")
        return parse_attach_channels(root)

    async def async_resolve_door_channel(self) -> int:
        """Resolve the door-station channel, auto-detecting it if needed."""
        if self._door_channel is not None:
            return self._door_channel
        selected: int | None = None
        try:
            selected = choose_door_channel(await self.async_attach_channels())
        except Exception:  # noqa: BLE001 - probing must never block a relay
            selected = None
        if selected is None:
            try:
                version = await self.async_product_version()
                selected = default_door_channel_for_version(version)
            except Exception:  # noqa: BLE001
                selected = None
        if selected is None:
            selected = self._fallback_channel
        self._door_channel = selected
        return selected

    async def _send(self, payload: bytes, content_type: str) -> tuple[int, str]:
        """POST one raw payload and return (HTTP status, response text)."""
        timeout = aiohttp.ClientTimeout(total=self._timeout)
        # Doorbells use a self-signed certificate on their local HTTPS CGI.
        # Disable verification only for this local device request.
        request_kwargs: dict[str, Any] = {}
        if self._scheme == SCHEME_HTTPS:
            request_kwargs["ssl"] = False
        async with asyncio.timeout(self._timeout + 2):
            async with self._session.post(
                self._url,
                data=payload,
                timeout=timeout,
                headers={"Content-Type": content_type},
                **request_kwargs,
            ) as response:
                text = await response.text()
                return response.status, text

    async def _post_raw(
        self, command: str, content: str = ""
    ) -> tuple[ET.Element, str]:
        """POST one XML command and return (parsed root, raw response)."""
        data = build_envelope(self._password, command, content)
        status, text = await self._send(
            data, "application/xml;charset=utf-8"
        )
        if status == 401:
            raise VimarError("401", raw=text)
        if status >= 400:
            raise VimarError(f"http-{status}", raw=text)

        try:
            root = ET.fromstring(text)
        except ET.ParseError as err:
            raise VimarError("invalid-xml", raw=text) from err

        code = parse_error(root)
        if code not in ("", "0"):
            raise VimarError(code, raw=text)
        return root, text

    async def _post(self, command: str, content: str = "") -> ET.Element:
        """POST one command and return the parsed XML envelope."""
        root, _ = await self._post_raw(command, content)
        return root

    async def async_product_version(self) -> str:
        """Read the firmware version from the read-only product info reply."""
        root = await self._post("get.product.info")
        version = root.findtext(".//version")
        return (version or "").strip()

    async def async_validate(self) -> str:
        """Validate host and auth code, returning the firmware version."""
        return await self.async_product_version()

    async def async_open_door(self, locknumber: int) -> None:
        """Fire one physical relay (1 or 2)."""
        lock = int(locknumber)
        channel = await self.async_resolve_door_channel()
        content = (
            f"<door>{channel}</door>"
            f"<locknumber>{lock}</locknumber>"
            f"<password>{escape(self._password)}</password>"
        )
        record: dict[str, Any] = {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "locknumber": lock,
            "door_channel": channel,
            "request_content": (
                f"<door>{channel}</door><locknumber>{lock}</locknumber>"
                "<password>[redacted]</password>"
            ),
        }
        try:
            _, raw = await self._post_raw("set.device.opendoor", content)
        except VimarError as err:
            record.update(ok=False, device_error=err.code, raw_response=err.raw)
            self._relay_history.append(record)
            raise
        except Exception as err:  # noqa: BLE001 - recorded then re-raised
            record.update(
                ok=False,
                transport_error=f"{type(err).__name__}: {err}",
            )
            self._relay_history.append(record)
            raise
        record.update(ok=True, device_error="0", raw_response=raw)
        self._relay_history.append(record)

    async def async_xml_command_report(
        self, command: str, content: str = ""
    ) -> dict[str, Any]:
        """Run a read-only command for diagnostics without ever raising."""
        result: dict[str, Any] = {
            "command": command,
            "endpoint": self._url,
            "ok": False,
            "http_status": None,
            "device_error": None,
            "raw_response": None,
        }
        try:
            status, text = await self._send(
                build_envelope(self._password, command, content),
                "application/xml;charset=utf-8",
            )
        except Exception as err:  # noqa: BLE001 - diagnostics must not fail
            result["transport_error"] = f"{type(err).__name__}: {err}"
            return result

        result["http_status"] = status
        result["raw_response"] = text
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            result["parse_error"] = "invalid-xml"
            return result

        code = parse_error(root)
        result["device_error"] = code or None
        result["ok"] = status == 200 and code in ("", "0")
        return result

    async def async_json_command_report(
        self, command: str, content: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Run a read-only JSON CGI command for diagnostics without raising."""
        result: dict[str, Any] = {
            "command": command,
            "endpoint": self._url,
            "ok": False,
            "http_status": None,
            "device_error": None,
            "raw_response": None,
        }
        try:
            status, text = await self._send(
                build_json_envelope(self._password, command, content),
                'application/json; charset="UTF-8"',
            )
        except Exception as err:  # noqa: BLE001 - diagnostics must not fail
            result["transport_error"] = f"{type(err).__name__}: {err}"
            return result

        result["http_status"] = status
        result["raw_response"] = text
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            result["parse_error"] = "invalid-json"
            return result

        body = data.get("body") if isinstance(data, dict) else None
        if isinstance(body, dict):
            error = body.get("error")
            result["device_error"] = error
            result["ok"] = status == 200 and str(error) == "0"
        else:
            result["parse_error"] = "missing-json-body"
        return result
