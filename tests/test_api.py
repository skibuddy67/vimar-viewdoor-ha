"""Offline tests for the Vimar CGI client helpers."""

from __future__ import annotations

import asyncio
import hashlib
from xml.etree import ElementTree as ET

import pytest

from custom_components.vimar_door.api import (
    VimarClient,
    VimarError,
    build_envelope,
    choose_door_channel,
    configuration_url,
    default_door_channel_for_model,
    default_door_channel_for_version,
    encode_device_password,
    normalize_scheme,
    parse_attach_channels,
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


def test_open_door_records_success_and_error_history() -> None:
    """Relay diagnostics capture raw responses without exposing the password."""
    ok_session = _RecordingSession(
        _FakeResponse(
            "<envelope><body><error>0</error><content/></body></envelope>"
        )
    )
    client = VimarClient(ok_session, "10.0.0.5", "ABCD1234")
    asyncio.run(client.async_open_door(2))
    history = client.relay_history
    assert len(history) == 1
    assert history[0]["ok"] is True
    assert history[0]["locknumber"] == 2
    assert history[0]["door_channel"] == 0
    assert "[redacted]" in history[0]["request_content"]
    assert "ABCD1234" not in history[0]["request_content"]
    assert "<error>0</error>" in history[0]["raw_response"]

    bad_raw = "<envelope><body><error>-10028</error></body></envelope>"
    bad_client = VimarClient(
        _RecordingSession(_FakeResponse(bad_raw)),
        "10.0.0.5",
        "ABCD1234",
    )
    with pytest.raises(VimarError) as err:
        asyncio.run(bad_client.async_open_door(1))
    assert err.value.code == "-10028"
    assert err.value.raw == bad_raw
    failed = bad_client.relay_history[0]
    assert failed["ok"] is False
    assert failed["device_error"] == "-10028"
    assert failed["raw_response"] == bad_raw


def test_configured_door_channel_is_used_in_xml_and_history() -> None:
    """The door channel option selects <door> and is recorded for diagnostics."""
    session = _RecordingSession(
        _FakeResponse(
            "<envelope><body><error>0</error><content/></body></envelope>"
        )
    )
    client = VimarClient(
        session, "10.0.0.5", "ABCD1234", door_channel=1
    )
    asyncio.run(client.async_open_door(1))
    assert len(session.calls) == 1
    payload = ET.fromstring(session.calls[0][1]["data"])
    assert payload.findtext(".//door") == "1"
    assert payload.findtext(".//locknumber") == "1"
    history = client.relay_history
    assert history[0]["door_channel"] == 1
    assert "<door>1</door>" in history[0]["request_content"]


def test_auto_door_channel_uses_attach_info() -> None:
    """Legacy/auto entries discover the channel with read-only attachInfo."""
    attach = (
        "<envelope><body><error>0</error><content><channelinfo>"
        "<channelList><channel><num>1</num>"
        "<lockinfo><lock><num>1</num></lock><enable>1</enable></lockinfo>"
        "</channel></channelList>"
        "</channelinfo></content></body></envelope>"
    )
    opened = "<envelope><body><error>0</error><content/></body></envelope>"

    class _TwoCallSession(_RecordingSession):
        def __init__(self) -> None:
            super().__init__()
            self.responses = [_FakeResponse(attach), _FakeResponse(opened)]

        def post(self, url: str, **kwargs: object) -> _FakeResponse:
            self.calls.append((url, kwargs))
            return self.responses.pop(0)

    session = _TwoCallSession()
    client = VimarClient(
        session,
        "10.0.0.5",
        "ABCD1234",
        fallback_channel=0,
    )
    asyncio.run(client.async_open_door(2))
    assert len(session.calls) == 2
    first = ET.fromstring(session.calls[0][1]["data"])
    assert first.findtext(".//command") == "get.device.attachInfo"
    second = ET.fromstring(session.calls[1][1]["data"])
    assert second.findtext(".//door") == "1"
    assert client.relay_history[-1]["door_channel"] == 1
    # Resolved once and cached; a second open does not probe again.
    session.responses = [_FakeResponse(opened)]
    session.calls.clear()
    asyncio.run(client.async_open_door(2))
    assert len(session.calls) == 1
    assert session.calls[0][1]["data"] and b"get.device.attachInfo" not in session.calls[0][1]["data"]


def test_auto_door_channel_falls_back_when_probe_fails() -> None:
    """A failed read-only probe must not prevent the relay command."""
    class _FailAttachSession(_RecordingSession):
        def post(self, url: str, **kwargs: object) -> _FakeResponse:
            self.calls.append((url, kwargs))
            body = kwargs["data"].decode()
            if "get.device.attachInfo" in body:
                return _FakeResponse("<not-xml>")
            return _FakeResponse(
                "<envelope><body><error>0</error></body></envelope>"
            )

    session = _FailAttachSession()
    client = VimarClient(
        session, "10.0.0.5", "ABCD1234", fallback_channel=0
    )
    asyncio.run(client.async_open_door(1))
    assert client.relay_history[-1]["door_channel"] == 0
    assert len(session.calls) == 3


def test_parse_attach_channels_supports_vendor_xml_variants() -> None:
    """Both channel/lock nesting variants resolve to the right channel."""
    old_style = (
        "<envelope><body><content><channelinfo><channellist>"
        "<channel><num>0</num><name>Entrance</name>"
        "<lockinfo><num>1</num><name>Door 1</name><enable>1</enable></lockinfo>"
        "<lockinfo><num>2</num><name>Door 2</name><enable>1</enable></lockinfo>"
        "</channel></channellist></channelinfo></content></body></envelope>"
    )
    new_style = (
        "<envelope><body><content><channelinfo><channelList>"
        "<channel><type>cam</type><num>1</num>"
        "<lockinfo><lock><num>2</num><name>Lock</name><enable>1</enable></lock>"
        "</lockinfo></channel></channelList></channelinfo></content></body></envelope>"
    )
    old = parse_attach_channels(old_style)
    new = parse_attach_channels(new_style)
    assert choose_door_channel(old) == 0
    assert old[0]["locks"] == [1, 2]
    assert choose_door_channel(new) == 1
    assert new[0]["enabled_locks"] == [2]
    assert parse_attach_channels("not xml") == []
    assert choose_door_channel([]) is None


def test_legacy_config_entry_shape_still_uses_channel_zero() -> None:
    """Old HA entries lack scheme/door_channel; they keep working on channel 0."""
    legacy_config = {
        "host": "192.168.1.5",
        "port": 80,
        "auth_code": "A" * 64,
        "name": "Cancelletto",
        "stream_port": 8556,
        "stream_url": "rtsp://127.0.0.1:8556/live",
        "two_way_audio": True,
        "bridge_mode": "embedded",
    }
    assert resolve_endpoint(legacy_config) == (SCHEME_HTTP, 80)

    class _LegacyDeviceSession(_RecordingSession):
        def __init__(self) -> None:
            super().__init__()
            self.calls = []

        def post(self, url: str, **kwargs: object) -> _FakeResponse:
            self.calls.append((url, kwargs))
            body = kwargs["data"].decode()
            if "get.device.attachInfo" in body:
                return _FakeResponse(
                    "<envelope><body><error>-1</error></body></envelope>"
                )
            if "get.product.info" in body:
                return _FakeResponse(
                    "<envelope><body><error>0</error><content>"
                    "<version>V401R001B002</version>"
                    "</content></body></envelope>"
                )
            return _FakeResponse(
                "<envelope><body><error>0</error></body></envelope>"
            )

    session = _LegacyDeviceSession()
    client = VimarClient(
        session,
        legacy_config["host"],
        legacy_config["auth_code"],
        legacy_config["port"],
        resolve_endpoint(legacy_config)[0],
        door_channel=None,
        fallback_channel=0,
    )
    asyncio.run(client.async_open_door(1))
    door = ET.fromstring(session.calls[-1][1]["data"])
    assert door.findtext(".//door") == "0"
    assert client.relay_history[-1]["door_channel"] == 0


def test_default_door_channel_model_heuristic() -> None:
    """Known older and newer model names get a sane fallback channel."""
    assert default_door_channel_for_model("IDS9457W") == 0
    assert default_door_channel_for_model("Vimar K42955 (IDS9457AW)") == 1
    assert default_door_channel_for_model(None) == 1
    assert default_door_channel_for_version("V401R001B002") == 0
    assert default_door_channel_for_version("V401R001B030") == 1
    assert default_door_channel_for_version("V100.R001.A333.00.G0078.B002") == 1
    assert default_door_channel_for_version("unknown") is None


def test_auto_door_channel_uses_firmware_when_attach_info_fails() -> None:
    """Firmware fallback auto-detects even when attachInfo returns -1."""
    opened = "<envelope><body><error>0</error><content/></body></envelope>"

    class _VersionSession(_RecordingSession):
        def __init__(self, version: str) -> None:
            super().__init__()
            self.version = version
            self.calls = []

        def post(self, url: str, **kwargs: object) -> _FakeResponse:
            self.calls.append((url, kwargs))
            body = kwargs["data"].decode()
            if "get.device.attachInfo" in body:
                return _FakeResponse(
                    "<envelope><body><error>-1</error></body></envelope>"
                )
            if "get.product.info" in body:
                return _FakeResponse(
                    "<envelope><body><error>0</error><content>"
                    f"<version>{self.version}</version>"
                    "</content></body></envelope>"
                )
            return _FakeResponse(opened)

    old_session = _VersionSession("V401R001B002")
    old_client = VimarClient(
        old_session, "10.0.0.5", "ABCD1234", fallback_channel=1
    )
    asyncio.run(old_client.async_open_door(1))
    assert old_client.relay_history[-1]["door_channel"] == 0
    old_door = ET.fromstring(old_session.calls[-1][1]["data"])
    assert old_door.findtext(".//door") == "0"

    new_session = _VersionSession("V401R001B030")
    new_client = VimarClient(
        new_session, "10.0.0.5", "ABCD1234", fallback_channel=0
    )
    asyncio.run(new_client.async_open_door(1))
    assert new_client.relay_history[-1]["door_channel"] == 1
    new_door = ET.fromstring(new_session.calls[-1][1]["data"])
    assert new_door.findtext(".//door") == "1"


def test_diagnostic_command_reports_never_raise() -> None:
    """XML/JSON raw command probes record responses and transport errors."""
    xml_session = _RecordingSession(
        _FakeResponse(
            "<envelope><body><error>0</error><content><x>1</x>"
            "</content></body></envelope>"
        )
    )
    client = VimarClient(xml_session, "10.0.0.5", "ABCD1234")
    report = asyncio.run(
        client.async_xml_command_report("get.device.attachInfo")
    )
    assert report["ok"] is True
    assert report["http_status"] == 200
    assert "<x>1</x>" in report["raw_response"]

    json_session = _RecordingSession(
        _FakeResponse('{"body":{"error":0,"content":{"lock":[]}}}')
    )
    json_client = VimarClient(json_session, "10.0.0.5", "ABCD1234")
    report = asyncio.run(
        json_client.async_json_command_report("get.lock.status")
    )
    assert report["ok"] is True
    assert report["device_error"] == 0
    url, kwargs = json_session.calls[0]
    assert url == "http://10.0.0.5:80/tdkcgi"
    assert kwargs["headers"]["Content-Type"].startswith("application/json")

    class _BrokenSession:
        def post(self, url: str, **kwargs: object):
            raise TimeoutError("timed out")

    broken = VimarClient(_BrokenSession(), "10.0.0.5", "ABCD1234")
    report = asyncio.run(broken.async_xml_command_report("get.product.info"))
    assert report["ok"] is False
    assert report["transport_error"] == "TimeoutError: timed out"
