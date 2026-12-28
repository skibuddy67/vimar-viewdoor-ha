"""Offline tests for local endpoint detection and options defaults."""

from __future__ import annotations

import asyncio

from custom_components.vimar_door.config_flow import (
    _async_detect_device,
    _coerce_door_channel,
    _embedded_options_schema,
    _manual_schema,
)
from custom_components.vimar_door.const import (
    AUTO_DOOR_CHANNEL,
    CONF_DOOR_CHANNEL,
    CONF_HOST,
    CONF_PORT,
    CONF_RELAY_VIDEO_SESSION,
    CONF_SCHEME,
    DEFAULT_HTTPS_PORT,
    DEFAULT_PORT,
    SCHEME_HTTP,
    SCHEME_HTTPS,
)


def _probe_with(monkeypatch, results):
    calls: list[tuple[int, str]] = []

    async def fake_probe(hass, host, port, auth_code, scheme):
        calls.append((port, scheme))
        return results[(port, scheme)]

    monkeypatch.setattr(
        "custom_components.vimar_door.config_flow._async_probe_endpoint",
        fake_probe,
    )
    return calls


def test_detection_prefers_https_443(monkeypatch) -> None:
    """A doorbell serving the CGI over HTTPS is detected on 443 first."""
    calls = _probe_with(
        monkeypatch,
        {
            (DEFAULT_HTTPS_PORT, SCHEME_HTTPS): (None, ""),
            (DEFAULT_PORT, SCHEME_HTTP): ("cannot_connect", "404"),
        },
    )
    errors, scheme, port = asyncio.run(
        _async_detect_device(
            object(), "10.0.0.5", "ABCD1234", False, "rtsp://127.0.0.1:8556/live"
        )
    )
    assert errors == {}
    assert (scheme, port) == (SCHEME_HTTPS, DEFAULT_HTTPS_PORT)
    assert calls == [(DEFAULT_HTTPS_PORT, SCHEME_HTTPS)]


def test_detection_falls_back_to_http_80(monkeypatch) -> None:
    """Older HTTP-only doorbells keep working through the 80 fallback."""
    calls = _probe_with(
        monkeypatch,
        {
            (DEFAULT_HTTPS_PORT, SCHEME_HTTPS): (
                "cannot_connect",
                "ClientConnectorError",
            ),
            (DEFAULT_PORT, SCHEME_HTTP): (None, ""),
        },
    )
    errors, scheme, port = asyncio.run(
        _async_detect_device(
            object(), "10.0.0.5", "ABCD1234", False, "rtsp://127.0.0.1:8556/live"
        )
    )
    assert errors == {}
    assert (scheme, port) == (SCHEME_HTTP, DEFAULT_PORT)
    assert calls == [
        (DEFAULT_HTTPS_PORT, SCHEME_HTTPS),
        (DEFAULT_PORT, SCHEME_HTTP),
    ]


def test_detection_stops_on_auth_error(monkeypatch) -> None:
    """A Vimar endpoint rejecting the auth code is not mistaken for HTTP."""
    calls = _probe_with(
        monkeypatch,
        {
            (DEFAULT_HTTPS_PORT, SCHEME_HTTPS): (
                "invalid_auth",
                "device error -1",
            ),
            (DEFAULT_PORT, SCHEME_HTTP): (None, ""),
        },
    )
    errors, _, _ = asyncio.run(
        _async_detect_device(
            object(), "10.0.0.5", "ABCD1234", False, "rtsp://127.0.0.1:8556/live"
        )
    )
    assert errors == {"base": "invalid_auth"}
    assert calls == [(DEFAULT_HTTPS_PORT, SCHEME_HTTPS)]


def test_detection_reports_cannot_connect_when_both_fail(monkeypatch) -> None:
    """Both endpoints failing keeps the existing cannot_connect error."""
    _probe_with(
        monkeypatch,
        {
            (DEFAULT_HTTPS_PORT, SCHEME_HTTPS): (
                "cannot_connect",
                "ClientConnectorError",
            ),
            (DEFAULT_PORT, SCHEME_HTTP): ("cannot_connect", "404"),
        },
    )
    errors, _, _ = asyncio.run(
        _async_detect_device(
            object(), "10.0.0.5", "ABCD1234", False, "rtsp://127.0.0.1:8556/live"
        )
    )
    assert errors == {"base": "cannot_connect"}


def test_options_schemas_keep_port_and_preserve_scheme() -> None:
    """Legacy entries show HTTP defaults; new entries keep HTTPS."""
    legacy = {
        CONF_HOST: "10.0.0.5",
        CONF_PORT: 80,
        "auth_code": "ABCD1234",
        "name": "Gate",
        "stream_port": 8556,
    }
    embedded = _embedded_options_schema(legacy)({})
    assert embedded[CONF_PORT] == 80
    assert embedded[CONF_SCHEME] == SCHEME_HTTP
    manual = _manual_schema(legacy)({})
    assert manual[CONF_PORT] == 80
    assert manual[CONF_SCHEME] == SCHEME_HTTP

    modern = {**legacy, CONF_PORT: 443, CONF_SCHEME: "https"}
    embedded = _embedded_options_schema(modern)({})
    assert embedded[CONF_PORT] == 443
    assert embedded[CONF_SCHEME] == SCHEME_HTTPS


def test_options_include_door_channel_and_preserve_explicit_value() -> None:
    """Legacy entries default to channel 0/direct relay; new options persist."""
    legacy = {
        CONF_HOST: "10.0.0.5",
        CONF_PORT: 80,
        "auth_code": "ABCD1234",
        "name": "Gate",
        "stream_port": 8556,
    }
    assert _embedded_options_schema(legacy)({})[CONF_DOOR_CHANNEL] == "0"
    assert _manual_schema(legacy)({})[CONF_DOOR_CHANNEL] == "0"
    assert _embedded_options_schema(legacy)({})[CONF_RELAY_VIDEO_SESSION] is False
    assert _manual_schema(legacy)({})[CONF_RELAY_VIDEO_SESSION] is False
    explicit = {
        **legacy,
        CONF_DOOR_CHANNEL: 1,
        CONF_RELAY_VIDEO_SESSION: True,
    }
    assert _embedded_options_schema(explicit)({})[CONF_DOOR_CHANNEL] == "1"
    assert (
        _embedded_options_schema(explicit)({})[CONF_RELAY_VIDEO_SESSION]
        is True
    )
    auto = {**legacy, CONF_DOOR_CHANNEL: AUTO_DOOR_CHANNEL}
    assert _embedded_options_schema(auto)({})[CONF_DOOR_CHANNEL] == str(
        AUTO_DOOR_CHANNEL
    )
    assert _coerce_door_channel(1) == 1
    assert _coerce_door_channel(-1) == AUTO_DOOR_CHANNEL
    assert _coerce_door_channel("bad") == 1
