#!/usr/bin/env python3
"""Vimar VIEW Door -> RTSP bridge with a single, lazy upstream session.

Architecture:

    go2rtc / any RTSP client
              |  (many TCP connections, each a normal RTSP session)
              v
        [front :8556]  proxy, counts viewers
              |  (1 TCP connection per viewer, but...)
              v
        [inner :8557]  quii-helper RTSP server
              |  (exactly ONE QVII device session)
              v
        192.168.1.50:34567

The inner server is started only when the first viewer arrives and is closed
a few seconds after the last viewer leaves.  A hard lock guarantees that at
most one QVII session ever exists, even across restarts and device errors.

Environment:
  CREDENTIALS        stream_credentials.json
  RTSP_BIND/RTSP_PORT  front listener (0.0.0.0:8556)
  INNER_PORT         loopback RTSP server (8557)
  STATUS_PORT        loopback JSON status (8558)
  LINGER_SECONDS     keep the device session after the last viewer (12)
  COOLDOWN_SECONDS   pause between a close and the next open (3)
  START_TIMEOUT      wait for the first keyframe/SPS before letting viewers in
  STALL_SECONDS      restart if no video for this long while viewers are on
  AUDIO              1 to advertise a PCMA 8 kHz track and forward E3 audio
  TALK               1 to start the loopback PCMA -> QVII talk bridge
  TALK_PORT          loopback talk TCP port (8560, read by vimar_talk.py)
  CLOUD_ACCOUNT      account JSON used to refresh a rotated stream key
  KEY_REFRESH        1 to auto-refresh the stream key after silent failures
  KEY_REFRESH_AFTER  consecutive failures before a refresh (1)
  KEY_REFRESH_COOLDOWN  seconds between cloud refreshes (600)
"""

from __future__ import annotations

import json
import os
import select
import signal
import socket
import sys
import threading
import time
import urllib.request
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from urllib.parse import urlsplit

import quii_helper.camera.streaming.rtsp as camera_rtsp
import quii_helper.streaming.rtsp.server as rtsp_server
from quii_helper import AutonomousConfig, Camera, CameraStreamCredentials
from quii_helper.camera.connection.session import CameraConnector
from quii_helper.media.audio import CameraAudioFrame
from quii_helper.media.audio.g711 import decode_g711, encode_g711
from quii_helper.media.frames.assembler_state import (
    KEY_FRAME_TAGS,
    MEDIA_PACKET_TYPES,
    access_unit_from_frame,
    frame_info_from_parsed_frame,
)
from quii_helper.protocols.quii.live_envelope import (
    build_live_play_packet_from_body,
)
from quii_helper.protocols.tcp.live.session import LanTcpSession
from quii_helper.streaming.h264 import H264LiveAssembler
from quii_helper.streaming.rtp.g711 import G711Format
from quii_helper.streaming.rtsp import RtspH264Server
from quii_helper.streaming.rtsp.client import RtspClient
from quii_helper.streaming.rtsp.request import parse_request
from quii_helper.streaming.rtsp.sdp import build_h264_sdp
from quii_helper.streaming.rtsp.transport import RtpTransport

try:  # package import (tests / integration)
    from . import vimar_talk as talk_module
except ImportError:  # script import (/config/vimar/serve_rtsp.py)
    try:
        import vimar_talk as talk_module
    except ImportError:  # pragma: no cover - optional backend
        talk_module = None  # type: ignore[assignment]

TalkServer = talk_module.TalkServer if talk_module is not None else None

try:
    from .vimar_cloud import refresh_stream_key
except ImportError:
    try:
        from vimar_cloud import refresh_stream_key
    except ImportError:  # pragma: no cover
        refresh_stream_key = None  # type: ignore[assignment]

try:
    from .vimar_ring import DEFAULT_ALARM_URL, DEFAULT_AUTH_URL, RingWatcher
except ImportError:
    try:
        from vimar_ring import DEFAULT_ALARM_URL, DEFAULT_AUTH_URL, RingWatcher
    except ImportError:  # pragma: no cover
        RingWatcher = None  # type: ignore[assignment]
        DEFAULT_AUTH_URL = "https://r1-2-sec.qvcloud.net/auth/user"
        DEFAULT_ALARM_URL = "https://r1-2-sec.qvcloud.net/UserAlarm"

CREDENTIALS = os.environ.get("CREDENTIALS", "/config/vimar/stream_credentials.json")
BIND = os.environ.get("RTSP_BIND", "0.0.0.0")
PORT = int(os.environ.get("RTSP_PORT", "8556"))
INNER_HOST = "127.0.0.1"
INNER_PORT = int(os.environ.get("INNER_PORT", "8557"))
STATUS_PORT = int(os.environ.get("STATUS_PORT", "8558"))
LINGER = float(os.environ.get("LINGER_SECONDS", "12"))
COOLDOWN = float(os.environ.get("COOLDOWN_SECONDS", "3"))
START_TIMEOUT = float(os.environ.get("START_TIMEOUT", "20"))
STOP_TIMEOUT = float(os.environ.get("STOP_TIMEOUT", "12"))
STALL = float(os.environ.get("STALL_SECONDS", "12"))
BLACK_CHECK = float(os.environ.get("BLACK_CHECK_SECONDS", "10"))
BLACK_BYTES = int(os.environ.get("BLACK_BYTES", "2000"))
GO2RTC_API = os.environ.get("GO2RTC_API", "http://127.0.0.1:1984").rstrip("/")
GO2RTC_SRC = os.environ.get("GO2RTC_SRC", "").strip()
MAX_SESSION = float(os.environ.get("MAX_SESSION_SECONDS", "60"))
BLOCK_HOLD = float(os.environ.get("BLOCK_HOLD_SECONDS", "20"))
UNBLOCK_IDLE = float(os.environ.get("UNBLOCK_IDLE_SECONDS", "15"))
RELAY_READY_TIMEOUT = float(os.environ.get("RELAY_READY_TIMEOUT", "8"))
RELAY_HOLD_TIMEOUT = float(os.environ.get("RELAY_HOLD_SECONDS", "15"))
MONITOR_INTERVAL = float(os.environ.get("MONITOR_INTERVAL_SECONDS", "2"))
DISABLED_H264 = os.environ.get("DISABLED_H264", "/config/vimar/disabled.h264")
MAX_CLIENTS = int(os.environ.get("MAX_CLIENTS", "64"))
DEVICE_HOST = os.environ.get("CAMERA_DEVICE_HOST", "192.168.1.50")
DEVICE_PORT = int(os.environ.get("CAMERA_STREAM_PORT", "34567"))
CHANNEL = int(os.environ.get("CAMERA_CHANNEL", "1"))
STREAM_ID = int(os.environ.get("CAMERA_STREAM_ID", "2"))
AUDIO = os.environ.get("AUDIO", "1").strip().lower() not in {
    "0", "false", "no", "off", ""
}
TALK = os.environ.get("TALK", "1").strip().lower() not in {
    "0", "false", "no", "off", ""
}
TALK_PORT = int(os.environ.get("TALK_PORT", "8560"))
CLOUD_ACCOUNT = os.environ.get(
    "CLOUD_ACCOUNT", "/config/vimar/cloud-account.json"
)
KEY_REFRESH = os.environ.get("KEY_REFRESH", "1").strip().lower() not in {
    "0", "false", "no", "off", ""
}
KEY_REFRESH_AFTER = int(os.environ.get("KEY_REFRESH_AFTER", "1"))
KEY_REFRESH_COOLDOWN = float(os.environ.get("KEY_REFRESH_COOLDOWN", "600"))
RING_WATCH = os.environ.get("RING_WATCH", "1").strip().lower() not in {
    "0", "false", "no", "off", ""
}
RING_WEBHOOK_URL = os.environ.get("RING_WEBHOOK_URL", "").strip()
RING_POLL_SECONDS = float(os.environ.get("RING_POLL_SECONDS", "5"))
RING_ERROR_SECONDS = float(os.environ.get("RING_ERROR_SECONDS", "30"))
RING_AUTH_URL = os.environ.get("CLOUD_AUTH_URL", DEFAULT_AUTH_URL)
RING_ALARM_URL = os.environ.get("CLOUD_ALARM_URL", DEFAULT_ALARM_URL)
CLOUD_DEVICE_ID = os.environ.get("CLOUD_DEVICE_ID", "").strip()

_log_lock = threading.Lock()


def log(msg: str) -> None:
    with _log_lock:
        print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


class AlwaysAudioRtspServer(RtspH264Server):
    """RTSP server with an always-present PCMA 8 kHz mono audio track.

    quii-helper's stock server advertises G.711 only after an E3 frame and
    answers 503 to DESCRIBE until then.  This doorbell sends no E3 audio in
    idle preview (and may only send it during a call), so hiding the track
    would either break the stream or prevent HA/go2rtc from negotiating audio.

    Advertise PCMA immediately and send silence until an E3 frame arrives.
    Mu-law and PCM16 frames are transcoded to A-law so the advertised format
    never changes.  Video-only clients simply ignore the silent track.
    """

    def __init__(self, *args, **kwargs) -> None:
        audio = bool(kwargs.get("audio", False))
        kwargs["audio"] = audio
        super().__init__(*args, **kwargs)
        self.audio_frames = 0
        self.audio_error = None
        self._audio_requested = audio
        self._audio_publish_lock = threading.Lock()
        self.talk_backchannel = TALK
        if audio:
            # Advertise the track before the first E3 frame.  A-law (PCMA)
            # is what the doorbell negotiates for talk and what go2rtc /
            # WebRTC support natively.
            self.audio_format = G711Format(4)
            self.audio_ready.set()

    def start(self):
        # RtspH264Server.start() calls _reset_media(), which clears the
        # format/event we set in __init__.
        super().start()
        if self._audio_requested:
            self.audio_format = G711Format(4)
            self.audio_ready.set()
        return self

    def _as_alaw(self, frame):
        """Return an A-law frame, transcoding mu-law/PCM16 if needed."""
        if frame.sample_rate != 8000 or frame.channels != 1:
            self.audio_error = (
                f"unsupported audio format {frame.sample_rate} Hz / "
                f"{frame.channels} ch"
            )
            return None
        if frame.codec == 4:
            return frame
        if frame.codec == 5:
            pcm = decode_g711(frame.data, 5)
            return replace(frame, data=encode_g711(pcm, 4), codec=4)
        if frame.codec == 9:
            if len(frame.data) % 2:
                self.audio_error = "odd PCM16 frame length"
                return None
            return replace(frame, data=encode_g711(frame.data, 4), codec=4)
        self.audio_error = f"unsupported audio codec {frame.codec}"
        return None

    def publish_audio(self, frame) -> None:
        # Preview E3 and the talk-channel reader can publish concurrently.
        with self._audio_publish_lock:
            try:
                self._publish_audio(frame)
            except Exception as exc:  # keep video alive on a bad audio frame
                self.audio_error = f"{type(exc).__name__}: {exc}"
                if self.audio_frames == 0:
                    log(f"audio frame dropped: {self.audio_error}")

    def _publish_audio(self, frame) -> None:
        if not self._running:
            return
        frame = self._as_alaw(frame)
        if frame is None:
            return
        super().publish_audio(frame)
        if self.audio_frames == 0:
            log("audio: first E3 frame received (PCMA/8000 mono)")
        self.audio_frames += 1


class GuardedLiveAssembler(H264LiveAssembler):
    """H.264 assembler that drops malformed E3 audio without killing video.

    quii-helper validates/constructs the audio frame inside ``feed_message``
    before calling the audio sink. Some firmware emits E3 packets with zero
    sample rate/channel fields or an invalid millisecond value; raising there
    stops the whole preview producer. Keep video alive and record the audio
    error on the RTSP server instead.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.audio_dropped = 0
        self.audio_coerced = 0
        self.video_fallback_publishes = 0

    def _report_audio_error(self, message: str) -> None:
        sink = self.audio_sink
        owner = getattr(sink, "__self__", None)
        if owner is not None and getattr(owner, "audio_error", None) is None:
            try:
                owner.audio_error = message
            except Exception:  # noqa: BLE001
                pass
        if self.audio_dropped == 1:
            log(f"audio frame dropped: {message}")

    def _audio_frame(self, frame):
        try:
            return CameraAudioFrame.from_cpacket(frame)
        except ValueError as exc:
            # A zero channel count is a known Qualvision quirk for mono G.711;
            # repair that single field when the rest of the metadata is valid.
            if (
                frame.get("channels") == 0
                and frame.get("sample_rate") == 8000
                and frame.get("codec") in (4, 5)
                and 0 <= int(frame.get("frame_ms", -1)) < 1000
            ):
                patched = dict(frame)
                patched["channels"] = 1
                try:
                    audio = CameraAudioFrame.from_cpacket(patched)
                except ValueError as exc2:
                    self.audio_dropped += 1
                    self._report_audio_error(f"{type(exc2).__name__}: {exc2}")
                    return None
                self.audio_coerced += 1
                return audio
            self.audio_dropped += 1
            self._report_audio_error(f"{type(exc).__name__}: {exc}")
            return None

    def feed_message(self, decoded):
        header = decoded.get("header")
        if header is None or header.packet_type not in MEDIA_PACKET_TYPES:
            return []
        payload = decoded.get("payload", b"")
        if not isinstance(payload, bytes):
            return []
        access_units = []
        for frame in self.packer.feed(payload):
            if frame["frame_tag"] == 0xE3:
                if self.audio_frame_observer is not None:
                    try:
                        self.audio_frame_observer(frame)
                    except Exception as exc:  # noqa: BLE001
                        self._report_audio_error(f"{type(exc).__name__}: {exc}")
                if self.audio_sink is not None:
                    audio = self._audio_frame(frame)
                    if audio is not None:
                        try:
                            self.audio_sink(audio)
                        except Exception as exc:  # noqa: BLE001
                            self.audio_dropped += 1
                            self._report_audio_error(
                                f"{type(exc).__name__}: {exc}"
                            )
                        else:
                            self.audio_frame_count += 1
            if self.wait_for_keyframe:
                if frame["frame_tag"] not in KEY_FRAME_TAGS:
                    continue
                self.wait_for_keyframe = False
            self.frame_count += 1
            self.frame_info.append(frame_info_from_parsed_frame(frame))
            access_unit = access_unit_from_frame(frame)
            if not access_unit:
                continue
            self.access_unit_count += 1
            access_units.append(access_unit)
            if self.frame_sink is not None:
                try:
                    self.frame_sink(access_unit, frame)
                except Exception as exc:  # noqa: BLE001 - keep video alive
                    self.video_fallback_publishes += 1
                    if self.video_fallback_publishes == 1:
                        log(
                            "video timestamp sink failed; "
                            f"falling back ({type(exc).__name__}: {exc})"
                        )
                    if self.sink is not None:
                        try:
                            self.sink(access_unit)
                        except Exception as exc2:  # noqa: BLE001
                            if self.video_fallback_publishes == 1:
                                log(
                                    "video publish failed: "
                                    f"{type(exc2).__name__}: {exc2}"
                                )
            elif self.sink is not None:
                try:
                    self.sink(access_unit)
                except Exception as exc:  # noqa: BLE001
                    self.video_fallback_publishes += 1
                    if self.video_fallback_publishes == 1:
                        log(
                            "video publish failed: "
                            f"{type(exc).__name__}: {exc}"
                        )
        return access_units


class TeardownLanTcpSession(LanTcpSession):
    """QVII LAN session that sends the native stream teardown before closing.

    The stock quii-helper session closes the socket immediately. Sending the
    native type-7 teardown (empty body, SHA256/AES envelope) tells the
    doorbell to release its single video session and monitor/call state right
    away instead of waiting for a device-side inactivity timeout.
    """

    def __init__(self, *args, **kwargs) -> None:
        self._io_lock = threading.RLock()
        self._closing = threading.Event()
        self.teardown_sent = False
        self.teardown_error_type = None
        super().__init__(*args, **kwargs)

    def open(self):
        with self._io_lock:
            if self._closing.is_set():
                raise RuntimeError("Video session is stopping")
            return super().open()

    def recv_message(self, *, timeout=1.0):
        with self._io_lock:
            if self._closing.is_set():
                raise RuntimeError("Video session is stopping")
            return super().recv_message(timeout=min(timeout, 1.0))

    def _maybe_send_keepalive(self):
        with self._io_lock:
            if not self._closing.is_set() and not self._closed.is_set():
                super()._maybe_send_keepalive()

    def close(self):
        self._closing.set()
        with self._io_lock:
            if self._closed.is_set():
                return
            try:
                if self._opened and getattr(
                    self._client, "crypto_mode", 2
                ) == 2:
                    self._client.transport.set_timeout(1.0)
                    packet = build_live_play_packet_from_body(
                        b"",
                        packet_type=7,
                        play_param=0,
                        crypto_mode=2,
                        sha_mode=1,
                        key=self._key,
                        encrypt=True,
                    )[2]
                    self._client.transport.send_all(packet)
                    self.teardown_sent = True
            except Exception as exc:  # noqa: BLE001 - always release socket
                self.teardown_error_type = type(exc).__name__
            finally:
                super().close()


class TeardownConnector(CameraConnector):
    """Camera connector whose LAN sessions send the native teardown."""

    def create_lan_session(self, *, channel=None):
        config = (
            self.config
            if channel is None
            else replace(self.config, channel=channel)
        )
        return TeardownLanTcpSession(config)


class NoWaitRtspClient(RtspClient):
    """Answer DESCRIBE immediately, with audio if the bridge advertises it.

    The stock client waits up to 5 s for video/SPS/PPS and answers 503 when
    the doorbell is still opening its stream.  The bridge's front proxy then
    drops the viewer and the lazy session closes, so every retry races the
    cold start.  This client returns the SDP immediately; the H.264 decoder
    parameters arrive in-band with the first IDR, exactly like the previous
    video-only bridge.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._backchannel = False

    def _handle_request(self, request_text: str) -> None:
        request = parse_request(request_text)
        if request is None:
            super()._handle_request(request_text)
            return
        method = request.method.upper()

        if method == "DESCRIBE":
            body = build_h264_sdp(
                connect_host=self.server.connect_host,
                payload_type=self.server.payload_type,
                audio_format=self.server.audio_format,
                parameter_sets=self.server.parameter_sets,
            )
            if getattr(self.server, "talk_backchannel", False):
                # go2rtc discovers this send-only track on the main session
                # and opens a second RTSP session for the microphone.
                body = body.rstrip("\r\n") + "\r\n"
                body += (
                    "m=audio 0 RTP/AVP 8\r\n"
                    "a=rtpmap:8 PCMA/8000/1\r\n"
                    "a=control:trackID=2\r\n"
                    "a=sendonly\r\n"
                )
            self._send_response(
                200,
                "OK",
                cseq=request.cseq,
                headers={
                    "Content-Type": "application/sdp",
                    "Content-Base": urlsplit(request.uri)
                    ._replace(
                        path=self.server.path.rstrip("/") + "/",
                        query="",
                        fragment="",
                    )
                    .geturl(),
                },
                body=body,
            )
            return

        if method == "SETUP":
            path = urlsplit(request.uri).path.rstrip("/")
            if path.endswith("trackID=2"):
                self._backchannel = True
                self.tracks.setdefault(2, RtpTransport(channel=4))
                transport = request.headers.get("transport", "")
                if "RTP/AVP/TCP" in transport.upper():
                    self._setup_tcp_transport(
                        request, transport, track_id=2
                    )
                else:
                    self._setup_udp_transport(
                        request, transport, track_id=2
                    )
                return

        if method == "PLAY" and self._backchannel:
            with self._send_lock:
                self.playing = True
                self._send_response(
                    200,
                    "OK",
                    cseq=request.cseq,
                    headers={"Session": self.server.session_id},
                )
            self._read_backchannel()
            return

        super()._handle_request(request_text)

    @staticmethod
    def _rtp_payload(packet: bytes) -> bytes:
        """Strip the RTP header (and CSRC/extension) from one packet."""
        if len(packet) < 12:
            return b""
        offset = 12 + 4 * (packet[0] & 0x0F)
        if packet[0] & 0x10:
            if len(packet) < offset + 4:
                return b""
            offset += (
                4
                + int.from_bytes(packet[offset + 2 : offset + 4], "big")
                * 4
            )
        return packet[offset:]

    def _read_backchannel(self) -> None:
        """Read interleaved RTP and forward PCMA to the talk server."""
        try:
            talk = socket.create_connection(
                ("127.0.0.1", TALK_PORT), timeout=2
            )
        except OSError as exc:
            log(f"rtsp backchannel: talk server unavailable: {exc}")
            return
        log("rtsp backchannel: connected to talk server")

        buffer = bytearray()
        try:
            self.sock.settimeout(1.0)
            while not self._closed and not self.server.stop_event.is_set():
                try:
                    chunk = self.sock.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    return
                if not chunk:
                    return
                buffer.extend(chunk)
                while buffer:
                    if buffer[0] == 0x24:  # interleaved RTP/RTCP '$'
                        if len(buffer) < 4:
                            break
                        channel = buffer[1]
                        length = int.from_bytes(buffer[2:4], "big")
                        if len(buffer) < 4 + length:
                            break
                        packet = bytes(buffer[4 : 4 + length])
                        del buffer[: 4 + length]
                        track = self.tracks.get(2)
                        if track is None or channel != track.channel:
                            # RTCP (channel + 1) or another track: never feed
                            # it to the talk socket as PCMA.
                            continue
                        payload = self._rtp_payload(packet)
                        if payload:
                            try:
                                talk.sendall(payload)
                            except OSError:
                                return
                        continue

                    end = buffer.find(b"\r\n\r\n")
                    if end < 0:
                        break
                    request = bytes(buffer[: end + 4])
                    del buffer[: end + 4]
                    if b"TEARDOWN" in request:
                        return
                    if request.startswith(b"OPTIONS"):
                        cseq = b""
                        for line in request.split(b"\r\n"):
                            if line.lower().startswith(b"cseq:"):
                                cseq = line.split(b":", 1)[1].strip()
                                break
                        try:
                            self.sock.sendall(
                                b"RTSP/1.0 200 OK\r\nCSeq: "
                                + cseq
                                + b"\r\n\r\n"
                            )
                        except OSError:
                            return
        finally:
            try:
                talk.close()
            except OSError:
                pass


# CameraRtspStream instantiates the class from its own module namespace.
camera_rtsp.RtspH264Server = AlwaysAudioRtspServer
camera_rtsp.H264LiveAssembler = GuardedLiveAssembler
# RtspH264Server._accept_loop looks up RtspClient in its own module.
rtsp_server.RtspClient = NoWaitRtspClient


class Bridge:
    def __init__(self) -> None:
        self.cond = threading.Condition(threading.RLock())
        self.clients = 0
        self.session = None
        self.camera = None
        self.stopping = False
        self.timer = None
        self.failures = 0
        self.error_streak = 0
        self.starts = 0
        self.stops = 0
        self.next_attempt_at = 0.0
        self.last_error = None
        self.started_at = 0.0
        self.last_reason = ""
        self.black_hits = 0
        self.last_frame_bytes = 0
        self.last_black_check = 0.0
        self.blocked = False
        self.last_client_at = time.time()
        self.dummy = None
        self.dummy_au = None
        self.dummy_stop = None
        self.dummy_lock = threading.RLock()
        self.block_consumers = None
        self.last_consumers = None
        self.consumer_error = None
        self.client_socks: set[socket.socket] = set()
        self.client_lock = threading.Lock()
        self.shutdown = threading.Event()
        self.talk_server = None
        self.credentials_path = CREDENTIALS
        self.last_key_refresh = 0.0
        self.key_refresh_error = None
        self.key_lock = threading.Lock()
        self.ring_watcher = None
        self.relay_lock = threading.RLock()
        self.relay_stream = None
        self.relay_owned = False
        self.relay_started_at = 0.0
        self.relay_prepares = 0
        self.relay_releases = 0
        self.relay_last_error = None

    # -- session management ------------------------------------------------
    def _spawn(self):
        saved = CameraStreamCredentials.load(self.credentials_path)
        cfg = AutonomousConfig(
            connection_mode="lan",
            device_host=DEVICE_HOST,
            stream_port=DEVICE_PORT,
            channel=CHANNEL,
            stream=STREAM_ID,
        )
        camera = Camera(
            config=cfg,
            connection_mode="lan",
            device_id=saved.device_id,
            stream_key=saved.stream_key,
            auth_code=saved.auth_code,
            status=lambda m: log(f"[quii] {m}"),
        )
        try:
            camera.connector = TeardownConnector(camera.config)
        except Exception as exc:  # noqa: BLE001 - keep stock close fallback
            log(
                "session teardown adapter unavailable: "
                f"{type(exc).__name__}: {exc}"
            )
        stream = camera.serve_rtsp(
            host=INNER_HOST,
            port=INNER_PORT,
            path="/live",
            audio=AUDIO,
            reconnect=False,
        )
        if self.talk_server is not None:
            # Open the talk channel and route visitor audio to the video E3
            # stream, which AlwaysAudioRtspServer publishes on track 1.
            self.talk_server.start_route(stream.server.video_ready)
        log(
            f"doorbell session opened on {DEVICE_HOST}:{DEVICE_PORT} "
            f"(audio {'on' if AUDIO else 'off'})"
        )
        return camera, stream

    def ensure_started(self):
        with self.cond:
            while self.stopping and not self.shutdown.is_set():
                self.cond.wait(0.5)
            if self.shutdown.is_set():
                return None
            stream = self.session
            if stream is None:
                if self.next_attempt_at - time.monotonic() > 0:
                    # In backoff: close the client at once so go2rtc retries
                    # instead of waiting on a silent socket (i/o timeout).
                    return None
                try:
                    camera, stream = self._spawn()
                except Exception as exc:  # device busy / network / credentials
                    self.failures += 1
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    backoff = min(30.0, COOLDOWN * (2 ** min(self.failures, 4)))
                    self.next_attempt_at = time.monotonic() + backoff
                    log(
                        f"doorbell session failed ({self.failures}): "
                        f"{self.last_error} (retry in {backoff:.0f}s)"
                    )
                    return None
                self.camera, self.session = camera, stream
                self.starts += 1
                self.started_at = time.time()
                self.failures = 0
                self.last_error = None

        # Return immediately: the inner RTSP server is already listening and
        # answers DESCRIBE with 503 + Retry-After until SPS/PPS are available.
        # Holding the client here made go2rtc's offer read time out.
        return stream

    def _wait_thread_dead(self, stream) -> None:
        thread = getattr(stream, "_thread", None)
        deadline = time.monotonic() + STOP_TIMEOUT
        while (
            thread is not None
            and thread.is_alive()
            and time.monotonic() < deadline
        ):
            time.sleep(0.2)

    def _maybe_refresh_key(self) -> None:
        """Refresh a rotated QVII key after repeated silent play replies."""
        if not KEY_REFRESH or refresh_stream_key is None:
            return
        if not os.path.exists(CLOUD_ACCOUNT):
            self.key_refresh_error = f"missing {CLOUD_ACCOUNT}"
            return
        now = time.time()
        if now - self.last_key_refresh < KEY_REFRESH_COOLDOWN:
            return
        if not self.key_lock.acquire(False):
            return
        try:
            self.last_key_refresh = now
            result = refresh_stream_key(
                CLOUD_ACCOUNT, self.credentials_path
            )
            if not result.get("ok"):
                self.key_refresh_error = result.get("error", "failed")
                log(f"stream key refresh failed: {self.key_refresh_error}")
                return
            self.key_refresh_error = None
            self.credentials_path = str(result["path"])
            if talk_module is not None:
                talk_module.CREDENTIALS = self.credentials_path
            if self.talk_server is not None:
                self.talk_server.stop_route()
            log(
                "stream key refresh: changed=%s key_len=%s path=%s"
                % (
                    result.get("changed"),
                    result.get("key_len"),
                    self.credentials_path,
                )
            )
            if result.get("changed"):
                # The next attempt should use the new key immediately.
                self.error_streak = 0
                self.next_attempt_at = 0.0
        finally:
            self.key_lock.release()

    def _close_session(self, reason: str, drop_clients: bool) -> None:
        with self.cond:
            if self.stopping or self.session is None:
                return
            self.stopping = True
            self.last_reason = reason
            stream, self.session = self.session, None
            if self.relay_stream is stream:
                self.relay_stream = None
                self.relay_owned = False
                self.relay_started_at = 0.0
        log(f"closing doorbell session ({reason})")
        if self.talk_server is not None:
            self.talk_server.stop_route()
        try:
            stream.close()
        except Exception as exc:
            log(f"close error: {exc}")
        self._wait_thread_dead(stream)
        if drop_clients:
            self._drop_clients()
        # Stay in the stopping state during the cooldown so no new session can
        # be opened while the doorbell is still releasing its single stream.
        delay = COOLDOWN
        if reason in ("error", "stall", "startup_stall"):
            self.error_streak += 1
            delay = min(60.0, 5.0 * (2 ** min(self.error_streak - 1, 3)))
            log(
                f"device backoff {delay:.0f}s "
                f"(consecutive failures: {self.error_streak})"
            )
            if self.error_streak >= KEY_REFRESH_AFTER:
                self._maybe_refresh_key()
        time.sleep(delay)
        with self.cond:
            self.stopping = False
            self.stops += 1
            self.cond.notify_all()
        log("doorbell session closed")

    def _drop_clients(self) -> None:
        with self.client_lock:
            socks = list(self.client_socks)
        for sock in socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    # -- viewer accounting -------------------------------------------------
    def viewer_joined(self) -> bool:
        with self.cond:
            if self.clients >= MAX_CLIENTS:
                return False
            self.clients += 1
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            log(f"viewer joined (clients={self.clients})")
            return True

    def viewer_left(self) -> None:
        self.last_client_at = time.time()
        with self.cond:
            self.clients = max(0, self.clients - 1)
            log(f"viewer left (clients={self.clients})")
            if self.clients == 0 and self.session is not None and not self.stopping:
                self.timer = threading.Timer(LINGER, self._idle_timeout)
                self.timer.daemon = True
                self.timer.start()
                log(f"idle timer armed ({LINGER:.0f}s)")

    def _idle_timeout(self) -> None:
        with self.cond:
            self.timer = None
            if self.clients > 0:
                return
        self._close_session("idle", drop_clients=False)

    # -- relay session control ---------------------------------------------
    def prepare_relay(self, timeout: float | None = None) -> dict:
        """Open or share the single QVII session before a relay command.

        The returned session is only released by ``release_relay`` when this
        call created it and no RTSP viewer is using it.
        """
        wait_ready = (
            RELAY_READY_TIMEOUT if timeout is None else max(0.0, float(timeout))
        )
        with self.relay_lock:
            with self.cond:
                if self.shutdown.is_set():
                    self.relay_last_error = "bridge shutting down"
                    return {
                        "ok": False,
                        "ready": False,
                        "owned": False,
                        "error": self.relay_last_error,
                    }
                stop_deadline = time.monotonic() + COOLDOWN + STOP_TIMEOUT + 5.0
                while (
                    self.stopping
                    and not self.shutdown.is_set()
                    and time.monotonic() < stop_deadline
                ):
                    self.cond.wait(0.05)
                if self.stopping:
                    self.relay_last_error = (
                        "previous doorbell session is still closing"
                    )
                    return {
                        "ok": False,
                        "ready": False,
                        "owned": False,
                        "error": self.relay_last_error,
                    }
                existing = self.session
                owned = existing is None
                if existing is None:
                    if self.next_attempt_at - time.monotonic() > 0:
                        self.relay_last_error = (
                            self.last_error or "doorbell session in backoff"
                        )
                        return {
                            "ok": False,
                            "ready": False,
                            "owned": False,
                            "error": self.relay_last_error,
                        }
                    stream = self.ensure_started()
                    if stream is None:
                        self.relay_last_error = (
                            self.last_error or "doorbell session unavailable"
                        )
                        return {
                            "ok": False,
                            "ready": False,
                            "owned": False,
                            "error": self.relay_last_error,
                        }
                    owned = True
                else:
                    stream = existing
                    # Preserve ownership across a repeated prepare of the same
                    # relay-created session (e.g. if the previous release was
                    # lost); never claim a viewer-owned session.
                    owned = bool(
                        self.relay_owned and self.relay_stream is existing
                    )
                self.relay_stream = stream
                self.relay_owned = owned
                self.relay_started_at = time.time()
                self.relay_prepares += 1
                self.relay_last_error = None
            deadline = time.monotonic() + wait_ready
            while (
                not stream.server.video_ready.is_set()
                and not self.shutdown.is_set()
                and time.monotonic() < deadline
            ):
                stream.server.video_ready.wait(
                    min(0.1, max(0.0, deadline - time.monotonic()))
                )
            ready = stream.server.video_ready.is_set()
            with self.cond:
                alive = self.session is stream and not self.stopping
            if not alive:
                self.relay_last_error = "session closed while preparing relay"
                return {
                    "ok": False,
                    "ready": False,
                    "owned": owned,
                    "error": self.relay_last_error,
                }
            return {
                "ok": True,
                "ready": ready,
                "owned": owned,
                "timeout": wait_ready,
            }

    def release_relay(self) -> dict:
        """Release a relay-created session if no viewer needs it anymore."""
        with self.relay_lock:
            with self.cond:
                self.relay_releases += 1
                stream = self.relay_stream
                owned = self.relay_owned
                self.relay_stream = None
                self.relay_owned = False
                self.relay_started_at = 0.0
                if stream is None or not owned:
                    return {
                        "ok": True,
                        "closed": False,
                        "reason": "no_owned_session",
                    }
                if self.session is not stream:
                    return {
                        "ok": True,
                        "closed": False,
                        "reason": "session_replaced",
                    }
                if self.clients > 0:
                    return {
                        "ok": True,
                        "closed": False,
                        "reason": "viewer_active",
                    }
            self._close_session("relay", drop_clients=False)
            return {
                "ok": True,
                "closed": self.session is None,
                "reason": "relay_complete",
            }

    # -- monitor -----------------------------------------------------------
    def _probe_frame_bytes(self) -> int | None:
        """Ask go2rtc for a JPEG frame and return its size (None on error)."""
        import urllib.request

        if not GO2RTC_API or not GO2RTC_SRC:
            return None
        url = f"{GO2RTC_API}/api/frame.jpeg?src={GO2RTC_SRC}"
        try:
            with urllib.request.urlopen(url, timeout=8) as resp:
                return len(resp.read())
        except Exception:
            return None

    # -- monitor -----------------------------------------------------------
    def _probe_consumers(self) -> int | None:
        if not GO2RTC_API or not GO2RTC_SRC:
            return None
        try:
            with urllib.request.urlopen(
                f"{GO2RTC_API}/api/streams", timeout=3
            ) as resp:
                data = json.load(resp)
            stream = data.get(GO2RTC_SRC) or {}
            self.consumer_error = None
            return len(stream.get("consumers") or [])
        except Exception as exc:
            self.consumer_error = f"{type(exc).__name__}: {exc}"
            return None

    def _unblock(self, reason: str) -> None:
        with self.dummy_lock:
            self.blocked = False
            self.block_consumers = None
            self.last_consumers = None
            srv, self.dummy = self.dummy, None
            stop, self.dummy_stop = self.dummy_stop, None
        if stop is not None:
            stop.set()
        if srv is not None:
            try:
                srv.close()
            except Exception:
                pass
        log(f"unblocked ({reason})")

    def _check_unblock(self) -> None:
        consumers = self._probe_consumers()
        if consumers is not None:
            if consumers != self.last_consumers:
                log(
                    f"blocked: consumers {self.last_consumers} -> {consumers} "
                    f"(baseline {self.block_consumers})"
                )
            self.last_consumers = consumers
            if self.block_consumers is None or consumers < self.block_consumers:
                self.block_consumers = consumers
            elif consumers > self.block_consumers:
                # A new WebRTC viewer (phone, new tab) asked for the stream:
                # treat it as a deliberate watch request.
                self._unblock(f"new viewer {consumers}>{self.block_consumers}")
                return
        if self.clients == 0 and time.time() - self.last_client_at >= UNBLOCK_IDLE:
            self._unblock(f"no viewers for {UNBLOCK_IDLE:.0f}s")

    def _load_disabled(self) -> bytes | None:
        try:
            with open(DISABLED_H264, "rb") as fh:
                data = fh.read()
            if data:
                log(f"disabled screen loaded ({len(data)} B)")
                return data
        except OSError as exc:
            log(f"disabled screen not available: {exc}")
        return None

    def ensure_dummy(self):
        """RTSP server showing the 'STREAM DISATTIVATO' frame."""
        with self.dummy_lock:
            if not self.blocked:
                return None
            if self.dummy is not None:
                return self.dummy
            srv = None
            for _ in range(25):
                try:
                    srv = RtspH264Server(
                        host=INNER_HOST, port=INNER_PORT, path="/live"
                    ).start()
                    break
                except OSError:
                    time.sleep(0.2)
            if srv is None:
                log("cannot start disabled-screen RTSP server")
                return None
            self.dummy = srv
            if self.dummy_au is None:
                self.dummy_au = self._load_disabled()
            if self.dummy_au:
                try:
                    srv.publish(self.dummy_au)
                except Exception as exc:
                    log(f"disabled screen publish failed: {exc}")
            self.dummy_stop = threading.Event()
            thread = threading.Thread(
                target=self._publish_disabled,
                args=(srv, self.dummy_stop),
                daemon=True,
            )
            thread.start()
            log("disabled screen serving on the inner RTSP")
            return srv

    def _publish_disabled(self, srv, stop_event: threading.Event) -> None:
        while not stop_event.is_set() and not self.shutdown.is_set():
            if self.dummy_au:
                try:
                    srv.publish(self.dummy_au)
                except Exception:
                    return
            stop_event.wait(1.0)

    def monitor(self) -> None:
        while not self.shutdown.is_set():
            self.shutdown.wait(MONITOR_INTERVAL)
            if self.shutdown.is_set():
                return
            if self.blocked:
                self._check_unblock()
                continue
            with self.cond:
                stream = self.session
                clients = self.clients
                relay_stream = self.relay_stream
                relay_owned = self.relay_owned
                relay_started_at = self.relay_started_at
            if stream is None:
                continue
            if (
                RELAY_HOLD_TIMEOUT > 0
                and relay_owned
                and relay_stream is stream
                and clients == 0
                and time.time() - relay_started_at >= RELAY_HOLD_TIMEOUT
            ):
                log(
                    f"relay session held for {RELAY_HOLD_TIMEOUT:.0f}s "
                    "without release, closing"
                )
                self._close_session("relay_timeout", drop_clients=False)
                continue
            error = getattr(stream, "_error", None)
            thread = getattr(stream, "_thread", None)
            dead = thread is not None and not thread.is_alive()
            if error is not None or dead:
                log(f"session ended unexpectedly: {error!r}")
                self._close_session("error", drop_clients=True)
                continue
            # A rotated stream key makes the doorbell accept TCP/setup/play
            # but never send a frame.  Do not wait forever for the first
            # keyframe; close and let the key refresher run.
            if (
                clients > 0
                and not stream.server.video_ready.is_set()
                and time.time() - self.started_at > START_TIMEOUT
            ):
                log(
                    f"no video after {START_TIMEOUT:.0f}s startup timeout, "
                    "restarting"
                )
                self._close_session("startup_stall", drop_clients=True)
                continue
            # Hard cap: never let a viewer hold the doorbell for more than
            # MAX_SESSION seconds (it blocks the call button / other features).
            # After the cap the session is closed and no new one is allowed
            # until the viewers actually leave (idle for UNBLOCK_IDLE seconds).
            if (
                MAX_SESSION > 0
                and clients > 0
                and time.time() - self.started_at >= MAX_SESSION
            ):
                log(
                    f"max session duration {MAX_SESSION:.0f}s reached, "
                    "closing and blocking new sessions"
                )
                self.blocked = True
                self.last_consumers = None
                self.block_consumers = self._probe_consumers()
                self._close_session("max_duration", drop_clients=True)
                self.ensure_dummy()
                continue

            if (
                stream.server.video_ready.is_set()
                and stream.server.last_video_at
                and time.time() - self.started_at > 30
            ):
                # healthy for a while: forgive previous failures
                self.error_streak = 0
            if (
                clients > 0
                and stream.server.video_ready.is_set()
                and stream.server.last_video_at
                and time.monotonic() - stream.server.last_video_at > STALL
            ):
                log(f"no video for >{STALL:.0f}s, restarting")
                self._close_session("stall", drop_clients=True)
                continue

            # The doorbell can go black on a long-lived session (device-side
            # blanking or the Vimar app taking the single stream). A fresh
            # session fixes it, so detect black frames and cycle the session.
            if (
                clients > 0
                and stream.server.video_ready.is_set()
                and time.time() - self.started_at > 20
                and time.monotonic() - self.last_black_check >= BLACK_CHECK
            ):
                self.last_black_check = time.monotonic()
                size = self._probe_frame_bytes()
                if size is not None:
                    self.last_frame_bytes = size
                    if size < BLACK_BYTES:
                        self.black_hits += 1
                        log(
                            f"black frame detected ({size} B, "
                            f"{self.black_hits}/2)"
                        )
                        if self.black_hits >= 2:
                            self.black_hits = 0
                            log("session is black, cycling the doorbell session")
                            self._close_session("black", drop_clients=True)
                            continue
                    else:
                        self.black_hits = 0

    # -- proxy -------------------------------------------------------------
    def handle_client(self, client: socket.socket) -> None:
        if not self.viewer_joined():
            client.close()
            return
        upstream = None
        try:
            if self.blocked:
                if self.ensure_dummy() is None:
                    return
            elif self.ensure_started() is None:
                return
            try:
                upstream = socket.create_connection(
                    (INNER_HOST, INNER_PORT), timeout=10
                )
            except OSError as exc:
                log(f"inner connect failed: {exc}")
                return
            with self.client_lock:
                self.client_socks.add(client)
                self.client_socks.add(upstream)
            self._relay(client, upstream)
        finally:
            with self.client_lock:
                self.client_socks.discard(client)
                if upstream is not None:
                    self.client_socks.discard(upstream)
            for sock in (client, upstream):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            self.viewer_left()

    def _relay(self, a: socket.socket, b: socket.socket) -> None:
        a.setblocking(False)
        b.setblocking(False)
        peers = {a: b, b: a}
        while not self.shutdown.is_set():
            try:
                readable, _, _ = select.select([a, b], [], [], 30)
            except (OSError, ValueError):
                return
            if not readable:
                continue
            for sock in readable:
                try:
                    data = sock.recv(65536)
                except BlockingIOError:
                    continue
                except OSError:
                    return
                if not data:
                    return
                try:
                    peers[sock].sendall(data)
                except OSError:
                    return

    # -- status ------------------------------------------------------------
    def status(self) -> dict:
        with self.cond:
            stream = self.session
            clients = self.clients
            return {
                "clients": clients,
                "inner_clients": stream.server.client_count if stream else 0,
                "session": stream is not None,
                "stopping": self.stopping,
                "ready": bool(stream and stream.server.video_ready.is_set()),
                "sps_pps": bool(stream and stream.server.parameter_sets),
                "audio_enabled": AUDIO,
                "audio": bool(stream and stream.server.audio_format is not None),
                "audio_format": getattr(
                    getattr(stream, "server", None), "audio_format", None
                ).encoding
                if stream is not None
                and stream.server.audio_format is not None
                else None,
                "audio_frames": int(
                    getattr(getattr(stream, "server", None), "audio_frames", 0)
                ),
                "audio_error": getattr(
                    getattr(stream, "server", None), "audio_error", None
                ),
                "uptime_s": round(time.time() - self.started_at, 1) if stream else 0,
                "starts": self.starts,
                "stops": self.stops,
                "failures": self.failures,
                "last_error": self.last_error,
                "last_reason": self.last_reason,
                "last_frame_bytes": self.last_frame_bytes,
                "black_hits": self.black_hits,
                "blocked": self.blocked,
                "dummy": self.dummy is not None,
                "consumers": self.last_consumers,
                "block_consumers": self.block_consumers,
                "consumer_error": self.consumer_error,
                "max_session_s": MAX_SESSION,
                "talk": self.talk_server.status()
                if self.talk_server is not None
                else None,
                "credentials_path": self.credentials_path,
                "key_refresh": {
                    "last": self.last_key_refresh,
                    "error": self.key_refresh_error,
                    "after": KEY_REFRESH_AFTER,
                    "cooldown": KEY_REFRESH_COOLDOWN,
                },
                "ring": self.ring_watcher.status()
                if self.ring_watcher is not None
                else {"enabled": False},
                "relay": {
                    "prepares": self.relay_prepares,
                    "releases": self.relay_releases,
                    "active": self.relay_stream is not None,
                    "owned": self.relay_owned,
                    "stream_matches": (
                        self.relay_stream is not None
                        and self.relay_stream is stream
                    ),
                    "last_error": self.relay_last_error,
                },
                "rtsp": f"rtsp://{BIND}:{PORT}/live",
            }


def make_status_server(bridge: Bridge) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, indent=2).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            self._send_json(200, bridge.status())

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path.rstrip("/") or "/"
            if path == "/prepare-relay":
                result = bridge.prepare_relay()
            elif path == "/release-after-relay":
                result = bridge.release_relay()
            else:
                self._send_json(404, {"ok": False, "error": "not found"})
                return
            self._send_json(200 if result.get("ok") else 503, result)

        def log_message(self, *args) -> None:  # silence
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", STATUS_PORT), Handler)
    httpd.daemon_threads = True
    return httpd


def status_server(bridge: Bridge) -> None:
    httpd = make_status_server(bridge)
    port = httpd.server_address[1]
    log(f"status on http://127.0.0.1:{port}/status")
    httpd.serve_forever()


def main() -> int:
    log(
        f"bridge: front {BIND}:{PORT} -> inner {INNER_HOST}:{INNER_PORT} "
        f"-> {DEVICE_HOST}:{DEVICE_PORT} (linger {LINGER:.0f}s)"
    )
    bridge = Bridge()

    def _term(*_args) -> None:
        log("SIGTERM: closing")
        bridge.shutdown.set()
        if bridge.ring_watcher is not None:
            bridge.ring_watcher.stop()
        if bridge.talk_server is not None:
            bridge.talk_server.stop()
        with bridge.cond:
            stream = bridge.session
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
        if bridge.dummy is not None:
            try:
                bridge.dummy.close()
            except Exception:
                pass
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)

    if TALK:
        if TalkServer is None:
            log("talk bridge unavailable (vimar_talk.py not importable)")
        else:
            bridge.talk_server = TalkServer()
            threading.Thread(
                target=bridge.talk_server.start,
                name="vimar-talk",
                daemon=True,
            ).start()

    if RING_WATCH and RingWatcher is not None:
        device_id = CLOUD_DEVICE_ID
        if not device_id:
            try:
                with open(CREDENTIALS, encoding="utf-8") as handle:
                    device_id = str(json.load(handle).get("device_id") or "")
            except (OSError, ValueError):
                device_id = ""
        if device_id:
            bridge.ring_watcher = RingWatcher(
                CLOUD_ACCOUNT,
                device_id,
                auth_url=RING_AUTH_URL,
                alarm_url=RING_ALARM_URL,
                webhook_url=RING_WEBHOOK_URL,
                poll_seconds=RING_POLL_SECONDS,
                error_seconds=RING_ERROR_SECONDS,
                log=lambda message: log(message),
            )
            bridge.ring_watcher.start()
        else:
            log("ring watcher disabled: no cloud device id")
    elif RING_WATCH:
        log("ring watcher unavailable (vimar_ring.py not importable)")
    else:
        log("ring watcher disabled by RING_WATCH")

    threading.Thread(target=status_server, args=(bridge,), daemon=True).start()
    threading.Thread(target=bridge.monitor, daemon=True).start()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((BIND, PORT))
    sock.listen(64)
    sock.settimeout(0.5)
    log(f"RTSP listening on rtsp://{BIND}:{PORT}/live")

    while not bridge.shutdown.is_set():
        try:
            client, addr = sock.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        threading.Thread(
            target=bridge.handle_client, args=(client,), daemon=True
        ).start()

    return 0


if __name__ == "__main__":
    sys.exit(main())
