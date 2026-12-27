"""Offline tests for the copy-pasteable integration diagnostics report."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from custom_components.vimar_door import diagnostics
from custom_components.vimar_door.const import (
    BRIDGE_MODE_EMBEDDED,
    CONF_AUTH_CODE,
    CONF_BRIDGE_MODE,
    CONF_HOST,
    CONF_NAME,
    CONF_PORT,
    CONF_SCHEME,
    CONF_STREAM_PORT,
    CONF_STREAM_URL,
    DOMAIN,
)

PRODUCT_XML = (
    "<envelope><body><error>0</error><content>"
    "<model>IDS9457AW</model><version>V100.R001.A333.00</version>"
    "</content></body></envelope>"
)
ATTACH_XML = (
    "<envelope><body><error>0</error><content><channelinfo>"
    "<channelList><channel><type>cam</type><num>1</num>"
    "<lockinfo><lock><num>2</num><name>Lock</name><enable>1</enable>"
    "</lock></lockinfo></channel></channelList>"
    "</channelinfo></content></body></envelope>"
)
GENERIC_XML = (
    "<envelope><body><error>0</error><content><ok>1</ok>"
    "</content></body></envelope>"
)
LOCK_JSON = {
    "body": {
        "error": 0,
        "content": {
            "lock": [
                {
                    "id": 2,
                    "name": "Lock",
                    "time": {"min": 1, "max": 10, "value": 3},
                }
            ]
        },
    }
}
BRIDGE_STATUS = {"session": True, "ready": True, "clients": 0}


class _FakeResponse:
    def __init__(self, status: int, text: str) -> None:
        self.status = status
        self._text = text

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False


class _FakeSession:
    """Answer XML/JSON CGI requests and the bridge status endpoint."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, str]] = []

    def post(self, url: str, **kwargs: object) -> _FakeResponse:
        payload = kwargs.get("data", b"")
        headers = kwargs.get("headers", {})
        content_type = ""
        if isinstance(headers, dict):
            content_type = str(headers.get("Content-Type", ""))
        raw = payload.decode() if isinstance(payload, bytes) else str(payload)
        self.requests.append((url, content_type, raw))
        if content_type.startswith("application/json"):
            parsed = json.loads(raw)
            command = parsed["body"]["command"]
            if command == "get.lock.status":
                return _FakeResponse(200, json.dumps(LOCK_JSON))
            return _FakeResponse(200, json.dumps({"body": {"error": 0}}))
        root = ET.fromstring(raw)
        command = root.findtext(".//command")
        if command == "get.product.info":
            return _FakeResponse(200, PRODUCT_XML)
        if command == "get.device.attachInfo":
            return _FakeResponse(200, ATTACH_XML)
        return _FakeResponse(200, GENERIC_XML)

    def get(self, url: str, **kwargs: object) -> _FakeResponse:
        self.requests.append((url, "", ""))
        return _FakeResponse(200, json.dumps(BRIDGE_STATUS))


class _OfflineSession:
    def post(self, url: str, **kwargs: object):
        raise OSError("doorbell unreachable")

    def get(self, url: str, **kwargs: object):
        raise OSError("bridge unreachable")


def _hass(tmp_path: Path, runtime: dict | None = None):
    class _Config:
        def path(self, *parts: str) -> str:
            return str(tmp_path.joinpath(*parts))

    return SimpleNamespace(
        data={DOMAIN: runtime or {}},
        config=_Config(),
    )


def _entry(**overrides):
    data = {
        CONF_HOST: "10.0.0.5",
        CONF_PORT: 443,
        CONF_SCHEME: "https",
        CONF_AUTH_CODE: "ABCD1234",
        CONF_NAME: "Gate",
        CONF_STREAM_PORT: 8556,
        CONF_STREAM_URL: "rtsp://127.0.0.1:8556/live",
        CONF_BRIDGE_MODE: BRIDGE_MODE_EMBEDDED,
    }
    data.update(overrides.pop("data", {}))
    return SimpleNamespace(
        entry_id="entry1",
        title="Gate",
        state="loaded",
        data=data,
        options=overrides.pop("options", {}),
    )


def test_diagnostics_report_collects_device_bridge_and_history(
    monkeypatch, tmp_path: Path
) -> None:
    """A working doorbell produces full raw responses without secrets."""
    session = _FakeSession()
    monkeypatch.setattr(
        diagnostics, "async_get_clientsession", lambda hass: session
    )
    runtime = {
        "entry1": SimpleNamespace(
            relay_history=[{"ok": True, "locknumber": 2, "device_error": "0"}]
        ),
        "stream_port:entry1": 8556,
        "stream_url:entry1": "rtsp://127.0.0.1:8556/live",
        "bridge:entry1": SimpleNamespace(
            _process=SimpleNamespace(returncode=None)
        ),
    }
    report = asyncio.run(
        diagnostics.async_get_config_entry_diagnostics(
            _hass(tmp_path, runtime), _entry()
        )
    )
    serialized = json.dumps(report)

    assert report["environment"]["integration_version"] == "0.5.1"
    assert report["config"]["resolved_scheme"] == "https"
    assert report["config"]["resolved_port"] == 443
    assert report["config"]["auth_code"] == {
        "present": True,
        "length": 8,
        "is_64_hex": False,
        "encoded_length": 64,
        "encoded_is_64_hex": True,
    }
    # The secret never appears anywhere in the report.
    assert "ABCD1234" not in serialized
    assert (
        report["device"]["xml_commands"]["get.device.attachInfo"][
            "raw_response"
        ]
        == ATTACH_XML
    )
    assert report["device"]["xml_commands"]["get.product.info"]["ok"] is True
    assert len(report["device"]["xml_commands"]) == len(
        diagnostics.XML_COMMANDS
    )
    assert report["device"]["json_commands"]["get.lock.status"]["ok"] is True
    assert report["device"]["alternate_endpoints"]
    assert all(
        probe["ok"] is True
        for probe in report["device"]["alternate_endpoints"]
    )
    assert report["relay_history"] == [
        {"ok": True, "locknumber": 2, "device_error": "0"}
    ]
    assert report["bridge"]["status"]["status"] == BRIDGE_STATUS
    assert report["bridge"]["process_running"] is True


def test_diagnostics_report_always_returns_when_everything_is_offline(
    monkeypatch, tmp_path: Path
) -> None:
    """Offline device/bridge errors are recorded and the report still builds."""
    session = _OfflineSession()
    monkeypatch.setattr(
        diagnostics, "async_get_clientsession", lambda hass: session
    )
    report = asyncio.run(
        diagnostics.async_get_config_entry_diagnostics(
            _hass(tmp_path), _entry()
        )
    )
    serialized = json.dumps(report)

    assert report["config"]["host"] == "10.0.0.5"
    assert report["environment"]["integration_version"] == "0.5.1"
    product = report["device"]["xml_commands"]["get.product.info"]
    assert product["ok"] is False
    assert product["transport_error"] == "OSError: doorbell unreachable"
    assert (
        report["device"]["skipped_commands"]["get.device.attachInfo"]
        == "endpoint unreachable"
    )
    assert report["device"]["alternate_endpoints"]
    assert all(
        "transport_error" in probe
        for probe in report["device"]["alternate_endpoints"]
    )
    assert "transport_error" in report["bridge"]["status"]
    assert report["bridge"]["managed"] is True
    assert "ABCD1234" not in serialized


def test_diagnostics_report_without_auth_code_never_raises(
    monkeypatch, tmp_path: Path
) -> None:
    """Half-configured entries still return a useful, non-error report."""
    monkeypatch.setattr(
        diagnostics, "async_get_clientsession", lambda hass: _FakeSession()
    )
    report = asyncio.run(
        diagnostics.async_get_config_entry_diagnostics(
            _hass(tmp_path), _entry(data={CONF_AUTH_CODE: ""})
        )
    )
    assert report["device"]["skipped"] is True
    assert "missing auth code" in report["device"]["error"]
    assert report["config"]["auth_code"]["present"] is False
    assert "unexpected_error" not in report
