"""Offline tests for bridge relay sync, audio guards and teardown."""

from __future__ import annotations

import asyncio
import json
import socket
import struct
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from custom_components.vimar_door.bridge import vimar_bridge
from custom_components.vimar_door.bridge.vimar_bridge import (
    AlwaysAudioRtspServer,
    Bridge,
    GuardedLiveAssembler,
    TeardownConnector,
    TeardownLanTcpSession,
    make_status_server,
)
from quii_helper import AutonomousConfig
from quii_helper.camera.streaming.rtsp import CameraRtspStream
from quii_helper.protocols.quii.crypto import aes_cbc_crypt

SPS = b"\x67\x42\x00\x1e\x95\xa8\x28\x0f\x00\x44\xfc\xb8\x08\x80"
PPS = b"\x68\xce\x06\xe2"
IDR = b"\x65\x88\x84\x00\x0a\xff\xff"
AU_PAYLOAD = b"\x00\x00\x00\x01" + SPS + b"\x00\x00\x00\x01" + PPS + b"\x00\x00\x00\x01" + IDR


def _stamp() -> int:
    now = time.localtime()
    return (
        ((now.tm_year - 2000) << 26)
        | (now.tm_mon << 22)
        | (now.tm_mday << 17)
        | (now.tm_hour << 12)
        | (now.tm_min << 6)
        | now.tm_sec
    )


def _cpacket(
    tag: int,
    payload: bytes,
    *,
    codec: int = 4,
    channels: int = 1,
    sample_rate: int = 8000,
    frame_ms: int = 0,
) -> bytes:
    blob = bytearray(20 + len(payload))
    blob[0:3] = b"\x00\x00\x01"
    blob[3] = tag
    struct.pack_into("<I", blob, 4, len(payload))
    struct.pack_into("<I", blob, 8, _stamp())
    struct.pack_into("<H", blob, 12, frame_ms)
    blob[0x0E] = codec
    blob[0x0F] = channels
    struct.pack_into("<H", blob, 0x10, sample_rate)
    blob[0x12:0x14] = b"\x00\x00"
    blob[20:] = payload
    return bytes(blob)


def _media_packet(payload: bytes):
    return {"header": SimpleNamespace(packet_type=0xA0), "payload": payload}


def test_guarded_assembler_survives_bad_audio_and_keeps_video() -> None:
    server = AlwaysAudioRtspServer(
        host="127.0.0.1", port=0, path="/live", audio=True
    ).start()
    assembler = GuardedLiveAssembler(
        sink=server.publish,
        audio_sink=server.publish_audio,
        frame_sink=server.publish_frame,
        wait_for_keyframe=True,
    )
    dummy = SimpleNamespace(
        assembler=assembler,
        _stop_event=threading.Event(),
        ready=False,
        _announce_ready_once=lambda: None,
    )
    try:
        # invalid sample rate must not raise out of feed_message
        CameraRtspStream._feed_assembler_message(
            dummy,
            _media_packet(
                _cpacket(
                    0xE3, b"\xd5" * 160, codec=4, channels=1, sample_rate=0
                )
            ),
        )
        assert assembler.audio_dropped == 1
        assert server.audio_error
        assert server.audio_frames == 0

        # channels=0 on mono G.711 is repaired and forwarded
        CameraRtspStream._feed_assembler_message(
            dummy,
            _media_packet(
                _cpacket(0xE3, b"\xd5" * 160, codec=4, channels=0)
            ),
        )
        assert assembler.audio_coerced == 1
        assert server.audio_frames == 1

        # video keyframe still produced after malformed audio
        frames = assembler.feed_message(
            _media_packet(
                _cpacket(
                    0xE1,
                    AU_PAYLOAD,
                    codec=1,
                    channels=0,
                    sample_rate=0,
                )
            )
        )
        assert frames
        assert assembler.access_unit_count == 1
    finally:
        server.close()


def test_guarded_and_stock_assemblers_match_on_valid_media() -> None:
    """The safety wrapper is behaviourally identical for normal video/audio."""
    from quii_helper.streaming.h264 import H264LiveAssembler as StockAssembler

    valid = [
        _media_packet(_cpacket(0xE3, b"\xd5" * 160, codec=4, channels=1)),
        _media_packet(_cpacket(0xE1, AU_PAYLOAD, codec=1, channels=0, sample_rate=0)),
    ]
    stock_units: list[bytes] = []
    guarded_units: list[bytes] = []
    stock_audio = []
    guarded_audio = []
    stock = StockAssembler(
        sink=stock_units.append,
        audio_sink=stock_audio.append,
        wait_for_keyframe=False,
    )
    guarded = GuardedLiveAssembler(
        sink=guarded_units.append,
        audio_sink=guarded_audio.append,
        wait_for_keyframe=False,
    )
    for packet in valid:
        stock.feed_message(packet)
        guarded.feed_message(packet)
    assert stock_units == guarded_units
    assert [f.data for f in stock_audio] == [f.data for f in guarded_audio]
    assert stock_audio[0].channels == guarded_audio[0].channels == 1
    assert guarded.audio_dropped == 0
    assert guarded.access_unit_count == stock.access_unit_count == 1


def test_camera_rtsp_stream_uses_guarded_assembler() -> None:
    """The patched quii-helper stream instantiates our audio-safe assembler."""
    server = AlwaysAudioRtspServer(
        host="127.0.0.1", port=0, path="/live", audio=True
    )
    dummy = SimpleNamespace(
        server=server,
        audio=True,
        _observe_audio_frame=lambda frame: None,
    )
    assembler = CameraRtspStream._new_assembler(dummy, wait_for_keyframe=True)
    assert isinstance(assembler, GuardedLiveAssembler)


def test_teardown_session_sends_type7_before_closing() -> None:
    config = AutonomousConfig(
        connection_mode="lan",
        device_host="10.0.0.5",
        stream_port=34567,
        channel=1,
        stream=2,
        stream_key="K" * 32,
        auth_code="A" * 64,
    )
    session = TeardownConnector(config).create_lan_session()
    sent: list[bytes] = []
    closed = {"called": False}

    class _Transport:
        def set_timeout(self, timeout: float) -> None:
            pass

        def send_all(self, packet: bytes) -> None:
            sent.append(packet)

    session._client = SimpleNamespace(  # type: ignore[assignment]
        crypto_mode=2,
        transport=_Transport(),
        close=lambda: closed.__setitem__("called", True),
    )
    session._opened = True
    session.close()
    assert session.teardown_sent is True
    assert len(sent) == 1
    header = aes_cbc_crypt(
        sent[0][:32], b"K" * 32, crypto_mode=2, decrypt=True
    )
    assert header[0] == 7
    assert closed["called"] is True


class _FakeServer:
    def __init__(self, ready_delay: float) -> None:
        self.video_ready = threading.Event()
        self.last_video_at = 0.0
        self.parameter_sets = "sps,pps"
        self.audio_format = None
        self.audio_frames = 0
        self.audio_error = None
        self.encoding = None
        if ready_delay <= 0:
            self.video_ready.set()
            self.last_video_at = time.monotonic()
        else:
            threading.Thread(
                target=self._mark_ready,
                args=(ready_delay,),
                daemon=True,
            ).start()

    def _mark_ready(self, delay: float) -> None:
        time.sleep(delay)
        self.video_ready.set()
        self.last_video_at = time.monotonic()

    @property
    def client_count(self) -> int:
        return 0


class _FakeStream:
    def __init__(self, ready_delay: float = 0.0) -> None:
        self.server = _FakeServer(ready_delay)
        self.closed = False
        self.close_count = 0
        self._error = None
        self.thread = SimpleNamespace(is_alive=lambda: not self.closed)
        self._talk = None

    def close(self) -> None:
        self.closed = True
        self.close_count += 1


def _make_bridge(
    monkeypatch, ready_delay: float = 0.0
) -> tuple[Bridge, list[_FakeStream]]:
    monkeypatch.setattr(vimar_bridge, "COOLDOWN", 0.01)
    bridge = Bridge()
    spawned: list[_FakeStream] = []

    def fake_spawn():
        stream = _FakeStream(ready_delay)
        spawned.append(stream)
        return SimpleNamespace(), stream

    monkeypatch.setattr(bridge, "_spawn", fake_spawn)
    monkeypatch.setattr(bridge, "_wait_thread_dead", lambda stream: None)
    return bridge, spawned


def test_prepare_release_cycles_do_not_block_or_leak(monkeypatch) -> None:
    bridge, spawned = _make_bridge(monkeypatch)
    first = bridge.prepare_relay(timeout=0.2)
    assert first["ok"] is True and first["owned"] is True and first["ready"]
    assert bridge.status()["relay"]["active"] is True
    released = bridge.release_relay()
    assert released["ok"] is True and released["closed"] is True
    assert bridge.session is None
    assert bridge.blocked is False
    assert spawns_closed(spawned[0])
    second = bridge.prepare_relay(timeout=0.2)
    assert second["ok"] is True and second["owned"] is True
    assert len(spawned) == 2
    bridge.release_relay()
    assert bridge.starts == 2 and bridge.stops == 2


def spawns_closed(stream: _FakeStream) -> bool:
    return stream.closed


def test_prepare_short_timeout_marks_not_ready(monkeypatch) -> None:
    bridge, _spawned = _make_bridge(monkeypatch, ready_delay=0.2)
    result = bridge.prepare_relay(timeout=0.03)
    assert result["ok"] is True
    assert result["ready"] is False
    bridge.release_relay()


def test_release_keeps_active_viewer_session(monkeypatch) -> None:
    bridge, spawned = _make_bridge(monkeypatch)
    prepared = bridge.prepare_relay(timeout=0.2)
    assert prepared["ok"]
    bridge.clients = 1
    released = bridge.release_relay()
    assert released == {
        "ok": True,
        "closed": False,
        "reason": "viewer_active",
    }
    assert bridge.session is spawned[0]
    assert not spawned[0].closed


def test_prepare_reuses_existing_viewer_session_and_release_leaves_it(
    monkeypatch,
) -> None:
    bridge, spawned = _make_bridge(monkeypatch)
    # A session that already existed before the relay press belongs to a
    # viewer/idle linger, not to the relay workflow.
    assert bridge.ensure_started() is spawned[0]
    shared = bridge.prepare_relay(timeout=0.2)
    assert shared["ok"] is True
    assert shared["owned"] is False
    released = bridge.release_relay()
    assert released["closed"] is False
    assert released["reason"] == "no_owned_session"
    assert bridge.session is spawned[0]


def test_repeated_prepare_keeps_relay_ownership_and_releases(monkeypatch) -> None:
    bridge, spawned = _make_bridge(monkeypatch)
    first = bridge.prepare_relay(timeout=0.2)
    assert first["owned"] is True
    second = bridge.prepare_relay(timeout=0.2)
    assert second["ok"] is True and second["owned"] is True
    assert bridge.session is spawned[0]
    released = bridge.release_relay()
    assert released["closed"] is True
    assert bridge.session is None
    assert spawned[0].closed


def test_monitor_closes_unreleased_relay_session(monkeypatch) -> None:
    bridge, spawned = _make_bridge(monkeypatch)
    monkeypatch.setattr(vimar_bridge, "RELAY_HOLD_TIMEOUT", 0.02)
    monkeypatch.setattr(vimar_bridge, "MONITOR_INTERVAL", 0.01)
    assert bridge.prepare_relay(timeout=0.2)["ok"]
    time.sleep(0.05)
    thread = threading.Thread(target=bridge.monitor, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 1.0
        while bridge.session is not None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert bridge.session is None
        assert spawned[0].closed
    finally:
        bridge.shutdown.set()
        thread.join(timeout=1.0)


def test_status_http_prepare_and_release_endpoints(monkeypatch) -> None:
    bridge, _spawned = _make_bridge(monkeypatch)
    monkeypatch.setattr(vimar_bridge, "STATUS_PORT", 0)
    httpd = make_status_server(bridge)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def post(path: str) -> dict:
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", method="POST", data=b""
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            return json.loads(response.read())

    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/status", timeout=3
        ) as response:
            status = json.loads(response.read())
        assert "relay" in status
        prepared = post("/prepare-relay")
        assert prepared["ok"] is True
        released = post("/release-after-relay")
        assert released["ok"] is True and released["closed"] is True
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/unknown",
                    method="POST",
                    data=b"",
                ),
                timeout=3,
            )
        assert err.value.code == 404
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=1.0)


def test_button_prepares_opens_and_releases_even_on_relay_error() -> None:
    from custom_components.vimar_door.api import VimarError
    from custom_components.vimar_door.button import (
        RelayGuard,
        VimarDoorButton,
    )
    from homeassistant.exceptions import HomeAssistantError

    events: list[object] = []
    entry = SimpleNamespace(
        entry_id="entry1",
        data={"host": "10.0.0.5", "port": 80, "name": "Gate"},
        options={},
    )

    class _Client:
        async def async_open_door(self, lock: int) -> None:
            events.append(("open", lock))
            raise VimarError("-10029")

    button = VimarDoorButton(
        entry,
        _Client(),
        RelayGuard(),
        "http://127.0.0.1:8558",
        locknumber=1,
        name="Gate (relay 1)",
        icon="mdi:gate",
    )

    async def fake_post(path: str, timeout: float):
        events.append(path)
        return {"ok": True, "closed": path == "/release-after-relay"}

    button._post_bridge = fake_post  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError):
        asyncio.run(button.async_press())
    assert events == [
        "/prepare-relay",
        ("open", 1),
        "/release-after-relay",
    ]
    assert button._guard.busy is False


def test_relay_control_base_stays_off_for_legacy_entries() -> None:
    from custom_components.vimar_door.button import relay_control_base
    from custom_components.vimar_door.const import (
        CONF_RELAY_VIDEO_SESSION,
        DOMAIN,
    )

    hass = SimpleNamespace(
        data={
            DOMAIN: {
                "stream_port:entry1": 8556,
                "bridge:entry1": object(),
            }
        }
    )
    # Legacy entry: option key absent -> no bridge controls, old direct path.
    assert relay_control_base(hass, "entry1", {}) is None
    assert (
        relay_control_base(
            hass, "entry1", {CONF_RELAY_VIDEO_SESSION: False}
        )
        is None
    )
    assert (
        relay_control_base(hass, "entry1", {CONF_RELAY_VIDEO_SESSION: True})
        == "http://127.0.0.1:8558"
    )
    # External bridge: no runtime bridge keys -> still no controls.
    external = SimpleNamespace(data={DOMAIN: {}})
    assert (
        relay_control_base(
            external, "entry1", {CONF_RELAY_VIDEO_SESSION: True}
        )
        is None
    )


def test_button_external_mode_skips_bridge_controls() -> None:
    from custom_components.vimar_door.button import (
        RelayGuard,
        VimarDoorButton,
    )

    events: list[object] = []
    entry = SimpleNamespace(
        entry_id="entry1",
        data={"host": "10.0.0.5", "port": 80, "name": "Gate"},
        options={},
    )

    class _Client:
        async def async_open_door(self, lock: int) -> None:
            events.append(("open", lock))

    button = VimarDoorButton(
        entry,
        _Client(),
        RelayGuard(),
        None,
        locknumber=2,
        name="Gate (relay 2)",
        icon="mdi:gate",
    )

    async def forbidden_post(path: str, timeout: float):
        raise AssertionError("external bridge must not be called")

    button._post_bridge = forbidden_post  # type: ignore[method-assign]
    asyncio.run(button.async_press())
    assert events == [("open", 2)]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
