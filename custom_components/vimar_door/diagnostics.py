"""Home Assistant diagnostics for the Vimar VIEW Door integration.

The report is intentionally read-only and defensive: every probe is wrapped so
an offline doorbell, an old firmware or a half-configured entry still produces
a complete, copy-pasteable JSON document. Secrets (auth code, passwords, cloud
credentials) are never included.
"""

from __future__ import annotations

import asyncio
import json
import platform
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    VimarClient,
    configuration_url,
    encode_device_password,
    resolve_endpoint,
)
from .const import (
    BRIDGE_MODE_EMBEDDED,
    CONF_AUTH_CODE,
    CONF_BRIDGE_MODE,
    CONF_DOOR_CHANNEL,
    CONF_HOST,
    CONF_NAME,
    CONF_PORT,
    CONF_RELAY_VIDEO_SESSION,
    CONF_SCHEME,
    CONF_STREAM_PORT,
    CONF_STREAM_URL,
    CONF_TWO_WAY,
    DEFAULT_HTTPS_PORT,
    DEFAULT_PORT,
    DOMAIN,
    PORT_OFFSET_STATUS,
    SCHEME_HTTP,
    SCHEME_HTTPS,
)

REPORT_VERSION = 1
DIAGNOSTIC_TIMEOUT = 4.0
PROBE_TIMEOUT = 2.5
BRIDGE_STATUS_TIMEOUT = 2.0
_HEX_64 = re.compile(r"[0-9a-fA-F]{64}")

# Read-only XML CGI commands queried for the report. Unsupported commands are
# kept in the report as errors rather than skipped so firmware differences are
# visible.
XML_COMMANDS: tuple[str, ...] = (
    "get.product.info",
    "get.product.time",
    "get.system.info",
    "get.system.general",
    "get.system.ability",
    "get.system.status",
    "get.system.upgradeversion",
    "get.network.config",
    "get.network.base",
    "get.network.workmode",
    "get.device.status",
    "get.device.attachInfo",
    "get.channelmanagement.config",
    "get.auto.unlock",
    "get.call.time",
)

# Newer firmware exposes lock timing/configuration through the JSON CGI flavour.
JSON_COMMANDS: tuple[str, ...] = ("get.lock.status",)


def _error_text(err: BaseException) -> str:
    """Return a compact, JSON-safe exception description."""
    message = str(err).strip()
    if message:
        return f"{type(err).__name__}: {message}"
    return type(err).__name__


def _safe_url(value: object) -> str:
    """Return a URL with credentials/query redacted when possible."""
    text = str(value or "")
    if not text:
        return ""
    try:
        parts = urlsplit(text)
        netloc = parts.netloc
        if "@" in netloc:
            netloc = "[redacted]@" + netloc.rsplit("@", 1)[1]
        query = "[redacted]" if parts.query else ""
        return urlunsplit((parts.scheme, netloc, parts.path, query, ""))
    except Exception:  # noqa: BLE001 - diagnostics must not fail on odd URLs
        return "[unparseable-url]"


def _auth_code_metadata(value: object) -> dict[str, Any]:
    """Describe the auth code shape without ever revealing the secret."""
    raw = str(value or "").strip()
    encoded = ""
    if raw:
        try:
            encoded = encode_device_password(raw)
        except Exception:  # noqa: BLE001
            encoded = ""
    return {
        "present": bool(raw),
        "length": len(raw),
        "is_64_hex": bool(_HEX_64.fullmatch(raw)),
        "encoded_length": len(encoded),
        "encoded_is_64_hex": bool(_HEX_64.fullmatch(encoded)),
    }


def _config_snapshot(entry: ConfigEntry) -> dict[str, Any]:
    """Return the non-secret part of the config entry."""
    config = {**entry.data, **entry.options}
    return {
        "host": config.get(CONF_HOST),
        "port": config.get(CONF_PORT),
        "scheme": config.get(CONF_SCHEME),
        "name": config.get(CONF_NAME),
        "stream_port": config.get(CONF_STREAM_PORT),
        "stream_url": _safe_url(config.get(CONF_STREAM_URL)),
        "bridge_mode": config.get(CONF_BRIDGE_MODE),
        "door_channel": config.get(CONF_DOOR_CHANNEL, "auto-legacy"),
        "relay_video_session": bool(
            config.get(CONF_RELAY_VIDEO_SESSION, False)
        ),
        "two_way_audio": bool(config.get(CONF_TWO_WAY, False)),
        "auth_code": _auth_code_metadata(config.get(CONF_AUTH_CODE)),
        "configuration_url": configuration_url(config)
        if config.get(CONF_HOST)
        else None,
    }


def _runtime_store(hass: HomeAssistant) -> dict[str, Any]:
    """Return hass.data[DOMAIN] safely even during failed setup."""
    data = getattr(hass, "data", None)
    if data is None or not hasattr(data, "get"):
        return {}
    try:
        store = data.get(DOMAIN)
    except Exception:  # noqa: BLE001
        return {}
    return store if isinstance(store, dict) else {}


def _credentials_presence(hass: HomeAssistant) -> dict[str, bool]:
    """Check that the private bridge files exist without reading them."""
    result = {"cloud_account": False, "stream_credentials": False}
    try:
        base = Path(hass.config.path("vimar_door"))
        result["cloud_account"] = (base / "cloud-account.json").is_file()
        result["stream_credentials"] = (
            base / "stream_credentials.json"
        ).is_file()
    except Exception:  # noqa: BLE001 - diagnostics must not fail
        pass
    return result


def _integration_version() -> str:
    """Read the integration version from manifest.json, safely."""
    try:
        manifest = json.loads(
            Path(__file__).with_name("manifest.json").read_text(
                encoding="utf-8"
            )
        )
        version = manifest.get("version")
        return str(version) if version else "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def _environment() -> dict[str, Any]:
    """Return Home Assistant / Python / OS versions."""
    try:
        from homeassistant.const import __version__ as ha_version
    except Exception:  # noqa: BLE001
        ha_version = "unknown"
    return {
        "integration_version": _integration_version(),
        "home_assistant_version": str(ha_version),
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "platform": sys.platform,
        "machine": platform.machine(),
    }


def _bridge_status_url(
    hass: HomeAssistant,
    entry: ConfigEntry,
    config: dict[str, Any],
) -> str | None:
    """Return the bridge status URL for the managed or external bridge."""
    store = _runtime_store(hass)
    runtime_port = store.get(f"stream_port:{entry.entry_id}")
    if isinstance(runtime_port, int) and runtime_port > 0:
        return (
            f"http://127.0.0.1:{runtime_port + PORT_OFFSET_STATUS}/status"
        )
    stream_url = str(config.get(CONF_STREAM_URL) or "")
    try:
        parts = urlsplit(stream_url)
        host = parts.hostname
        port = parts.port
    except Exception:  # noqa: BLE001
        return None
    if not host or not port:
        return None
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return f"http://{host}:{port + PORT_OFFSET_STATUS}/status"


async def _fetch_bridge_status(
    session: aiohttp.ClientSession, url: str | None
) -> dict[str, Any]:
    """Fetch the bridge JSON status without raising."""
    if not url:
        return {"ok": False, "error": "bridge status URL not configured"}
    result: dict[str, Any] = {"url": url, "ok": False}
    try:
        timeout = aiohttp.ClientTimeout(total=BRIDGE_STATUS_TIMEOUT)
        async with asyncio.timeout(BRIDGE_STATUS_TIMEOUT + 1):
            async with session.get(url, timeout=timeout) as response:
                status = response.status
                text = await response.text()
    except Exception as err:  # noqa: BLE001 - diagnostics must not fail
        result["transport_error"] = _error_text(err)
        return result

    result["http_status"] = status
    result["ok"] = status == 200
    if status == 200:
        try:
            result["status"] = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            result["raw_response"] = text
    else:
        result["raw_response"] = text
    return result


async def _probe_alternate_endpoints(
    session: aiohttp.ClientSession,
    host: str,
    auth_code: str,
    configured: tuple[str, int],
    configured_result: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Probe the other standard endpoint and retry failed commands there.

    Some firmware builds accept read-only commands over HTTPS but reject
    them with ``error -1`` over legacy HTTP (or vice versa). Every failed or
    skipped command from the configured endpoint is retried on each alternate
    endpoint that answers ``get.product.info``.
    """
    probes: list[dict[str, Any]] = []
    retries: list[dict[str, Any]] = []
    configured_xml = configured_result.get("xml_commands", {})
    configured_json = configured_result.get("json_commands", {})

    for scheme, port in (
        (SCHEME_HTTPS, DEFAULT_HTTPS_PORT),
        (SCHEME_HTTP, DEFAULT_PORT),
    ):
        if (scheme, port) == configured:
            continue
        probe = VimarClient(
            session,
            host,
            auth_code,
            port,
            scheme,
            timeout=PROBE_TIMEOUT,
        )
        try:
            product = await probe.async_xml_command_report(
                "get.product.info"
            )
        except Exception as err:  # noqa: BLE001 - keep other probes
            product = {"transport_error": _error_text(err)}
        probes.append(
            {
                "scheme": scheme,
                "port": port,
                "url": product.get("endpoint") or probe.url,
                "ok": product.get("ok"),
                "http_status": product.get("http_status"),
                "device_error": product.get("device_error"),
                "parse_error": product.get("parse_error"),
                "transport_error": product.get("transport_error"),
                "raw_response": product.get("raw_response"),
            }
        )
        if not product.get("ok"):
            continue

        xml_retry = [
            command
            for command in XML_COMMANDS
            if not (configured_xml.get(command) or {}).get("ok")
        ]
        json_retry = [
            command
            for command in JSON_COMMANDS
            if not (configured_json.get(command) or {}).get("ok")
        ]
        if not xml_retry and not json_retry:
            continue

        retry_client = VimarClient(
            session,
            host,
            auth_code,
            port,
            scheme,
            timeout=DIAGNOSTIC_TIMEOUT,
        )
        retry_result: dict[str, Any] = {
            "scheme": scheme,
            "port": port,
            "url": retry_client.url,
            "xml_commands": {},
            "json_commands": {},
            "skipped_commands": {},
        }
        reachable = True
        for index, command in enumerate(xml_retry):
            if command == "get.product.info":
                report = product
            else:
                try:
                    report = await retry_client.async_xml_command_report(
                        command
                    )
                except Exception as err:  # noqa: BLE001 - keep report
                    report = {"transport_error": _error_text(err)}
            retry_result["xml_commands"][command] = report
            if report.get("transport_error"):
                reachable = False
                for rest in xml_retry[index + 1 :]:
                    retry_result["skipped_commands"][rest] = (
                        "endpoint unreachable"
                    )
                break

        if reachable:
            for command in json_retry:
                try:
                    report = await retry_client.async_json_command_report(
                        command
                    )
                except Exception as err:  # noqa: BLE001 - keep report
                    report = {"transport_error": _error_text(err)}
                retry_result["json_commands"][command] = report
        else:
            for command in json_retry:
                retry_result["skipped_commands"][command] = (
                    "endpoint unreachable"
                )
        retries.append(retry_result)
    return probes, retries


async def _collect_device_info(
    session: aiohttp.ClientSession,
    host: str,
    auth_code: str,
    scheme: str,
    port: int,
) -> dict[str, Any]:
    """Query the read-only CGI commands, stopping when the device disappears."""
    client = VimarClient(
        session,
        host,
        auth_code,
        port,
        scheme,
        timeout=DIAGNOSTIC_TIMEOUT,
    )
    result: dict[str, Any] = {
        "endpoint": client.url,
        "xml_commands": {},
        "json_commands": {},
        "skipped_commands": {},
    }

    first = await client.async_xml_command_report(XML_COMMANDS[0])
    result["xml_commands"][XML_COMMANDS[0]] = first

    reachable = not first.get("transport_error")
    if reachable and not first.get("parse_error"):
        for command in XML_COMMANDS[1:]:
            report = await client.async_xml_command_report(command)
            result["xml_commands"][command] = report
            if report.get("transport_error"):
                # Device stopped responding mid-report; avoid waiting for
                # every remaining command timeout.
                reachable = False
                result["stopped_after"] = command
                break
    else:
        reason = (
            "endpoint returned non-XML response"
            if first.get("parse_error")
            else "endpoint unreachable"
        )
        for command in XML_COMMANDS[1:]:
            result["skipped_commands"][command] = reason

    if reachable:
        for command in JSON_COMMANDS:
            result["json_commands"][command] = (
                await client.async_json_command_report(command)
            )
    else:
        for command in JSON_COMMANDS:
            result["skipped_commands"][command] = "endpoint unreachable"

    try:
        probes, retries = await _probe_alternate_endpoints(
            session, host, auth_code, (scheme, port), result
        )
        result["alternate_endpoints"] = probes
        result["endpoint_retries"] = retries
    except Exception as err:  # noqa: BLE001 - keep the collected responses
        result["alternate_endpoints"] = [{"error": _error_text(err)}]
        result["endpoint_retries"] = []
    return result


async def _build_report(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Build the full diagnostics dictionary."""
    config = {**entry.data, **entry.options}
    store = _runtime_store(hass)
    session = async_get_clientsession(hass)

    report: dict[str, Any] = {
        "report_version": REPORT_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(
            timespec="seconds"
        ),
        "entry": {
            "entry_id": entry.entry_id,
            "title": entry.title,
            "state": str(getattr(entry, "state", "unknown")),
        },
        "environment": _environment(),
        "credentials_files": _credentials_presence(hass),
        "config": _config_snapshot(entry),
        "bridge": {},
        "relay_history": [],
        "relay_history_note": (
            "Reload the integration, press each relay button once in Home "
            "Assistant, then download diagnostics again to capture each "
            "set.device.opendoor response."
        ),
    }

    # Relay history from the live client (if the entry is loaded).
    try:
        client = store.get(entry.entry_id)
        history = getattr(client, "relay_history", None)
        if isinstance(history, list):
            report["relay_history"] = history
        elif client is not None:
            report["relay_history"] = []
    except Exception as err:  # noqa: BLE001
        report["relay_history"] = [{"error": _error_text(err)}]

    # Bridge status (managed or legacy external).
    try:
        bridge_runtime = store.get(f"bridge:{entry.entry_id}")
        status_url = _bridge_status_url(hass, entry, config)
        report["bridge"] = {
            "managed": config.get(CONF_BRIDGE_MODE, BRIDGE_MODE_EMBEDDED)
            == BRIDGE_MODE_EMBEDDED,
            "process_running": bool(
                bridge_runtime is not None
                and getattr(bridge_runtime, "_process", None) is not None
                and getattr(
                    getattr(bridge_runtime, "_process", None),
                    "returncode",
                    None,
                )
                is None
            ),
            "runtime_stream_port": store.get(
                f"stream_port:{entry.entry_id}"
            ),
            "runtime_stream_url": _safe_url(
                store.get(f"stream_url:{entry.entry_id}")
            ),
            "status": await _fetch_bridge_status(session, status_url),
        }
    except Exception as err:  # noqa: BLE001
        report["bridge"] = {"error": _error_text(err)}

    # Read-only device probes. Only run if we have a host/auth code; otherwise
    # record why they were skipped.
    try:
        host = str(config.get(CONF_HOST) or "").strip()
        auth_code = str(config.get(CONF_AUTH_CODE) or "").strip()
        scheme, port = resolve_endpoint(config)
        report["config"]["resolved_scheme"] = scheme
        report["config"]["resolved_port"] = port
        if not host:
            report["device"] = {
                "error": "missing host in configuration",
                "skipped": True,
            }
        elif not auth_code:
            report["device"] = {
                "error": "missing auth code in configuration",
                "skipped": True,
            }
        else:
            report["device"] = await _collect_device_info(
                session, host, auth_code, scheme, port
            )
    except Exception as err:  # noqa: BLE001 - diagnostics must never raise
        report["device"] = {
            "error": _error_text(err),
            "skipped": True,
        }

    return report


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return a defensive, copy-pasteable diagnostics report for an entry."""
    report: dict[str, Any] = {
        "report_version": REPORT_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(
            timespec="seconds"
        ),
        "entry": {
            "entry_id": getattr(entry, "entry_id", "unknown"),
            "title": getattr(entry, "title", "unknown"),
            "state": str(getattr(entry, "state", "unknown")),
        },
    }
    try:
        report = await _build_report(hass, entry)
    except Exception as err:  # noqa: BLE001 - always return something
        report["unexpected_error"] = _error_text(err)
    return report
