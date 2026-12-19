"""Offline tests for the Vimar CGI client helpers."""

from __future__ import annotations

import asyncio
import hashlib
from xml.etree import ElementTree as ET

from custom_components.vimar_door.api import (
    VimarClient,
    build_envelope,
    configuration_url,
    encode_device_password,
    normalize_scheme,
    parse_error,
    resolve_endpoint,
)
from custom_components.vimar_door.const import (
    CONF_HOST,
    CONF_PORT,
    CONF_SCHEME,
    SCHEME_HTTP,
    SCHEME_HTTPS,
)


class _FakeResponse:
    def __init__(self, text: str = "<envelope><body/></envelope>") -> None:
        self.status = 200
        self._text = text

    def raise_for_status(self) -> None:
        return None

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False


class _RecordingSession:
    def __init__(self, response: _FakeResponse | None = None) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self._response = response or _FakeResponse()

    def post(self, url: str, **kwargs: object) -> _FakeResponse:
        self.calls.append((url, kwargs))
        return self._response


def test_password_64_hex_is_kept_verbatim() -> None:
    """The cloud out-auth-code is already the password hash."""
    code = "A" * 64
    assert encode_device_password(code) == "a" * 64


def test_sticker_code_is_sha256_hashed() -> None:
    """Short label codes are hashed like the app does."""
    code = "ABCD1234"
    assert encode_device_password(code) == hashlib.sha256(
        code.encode()
    ).hexdigest()


def test_envelope_contains_command_and_escaped_password() -> None:
    """The XML envelope is well formed and escapes special characters."""
    raw = build_envelope("a&b", "get.product.info").decode()
    root = ET.fromstring(raw)
    assert root.findtext(".//command") == "get.product.info"
    assert root.findtext(".//password") == "a&b"
    assert root.findtext(".//username") == "adminapp2"


def test_parse_error_success_and_failure() -> None:
    """The `<error>` element is optional on success."""
    assert parse_error(ET.fromstring("<envelope><body/></envelope>")) == ""
    assert (
        parse_error(
            ET.fromstring("<envelope><body><error>0</error></body></envelope>")
        )
        == "0"
    )
    assert (
        parse_error(
            ET.fromstring(
                "<envelope><body><error>-10028</error></body></envelope>"
            )
        )
        == "-10028"
    )


def test_legacy_config_defaults_to_http_port_80() -> None:
    """Configs stored before the scheme field keep speaking HTTP as before."""
    assert normalize_scheme(None) == SCHEME_HTTP
    assert normalize_scheme("https") == SCHEME_HTTPS
    assert normalize_scheme("HTTPS") == SCHEME_HTTPS
    assert resolve_endpoint({CONF_HOST: "10.0.0.5", CONF_PORT: 80}) == (
        SCHEME_HTTP,
        80,
    )
    assert resolve_endpoint({CONF_HOST: "10.0.0.5", CONF_PORT: 8080}) == (
        SCHEME_HTTP,
        8080,
    )


def test_explicit_https_config_is_preserved() -> None:
    """New configs keep the detected HTTPS scheme and port."""
    assert resolve_endpoint(
        {CONF_HOST: "10.0.0.5", CONF_PORT: 443, CONF_SCHEME: "https"}
    ) == (SCHEME_HTTPS, 443)
    assert (
        configuration_url(
            {CONF_HOST: "10.0.0.5", CONF_PORT: 443, CONF_SCHEME: "https"}
        )
        == "https://10.0.0.5/"
    )
    assert (
        configuration_url(
            {CONF_HOST: "10.0.0.5", CONF_PORT: 8443, CONF_SCHEME: "https"}
        )
        == "https://10.0.0.5:8443/"
    )
    assert (
        configuration_url({CONF_HOST: "10.0.0.5", CONF_PORT: 80})
        == "http://10.0.0.5/"
    )


def test_https_client_disables_certificate_verification() -> None:
    """The self-signed local HTTPS endpoint must accept its certificate."""
    session = _RecordingSession(
        _FakeResponse("<envelope><body><version>1.2.3</version></body></envelope>")
    )
    client = VimarClient(
        session, "10.0.0.5", "ABCD1234", 443, SCHEME_HTTPS
    )
    assert asyncio.run(client.async_validate()) == "1.2.3"
    url, kwargs = session.calls[0]
    assert url == "https://10.0.0.5:443/tdkcgi"
    assert kwargs["ssl"] is False


def test_default_client_stays_on_plain_http() -> None:
    """Callers using the old constructor signature still hit HTTP port 80."""
    session = _RecordingSession()
    client = VimarClient(session, "10.0.0.5", "ABCD1234")
    asyncio.run(client.async_validate())
    url, kwargs = session.calls[0]
    assert url == "http://10.0.0.5:80/tdkcgi"
    assert "ssl" not in kwargs
