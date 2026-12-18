"""Live Genesys AudioHook v2 WebSocket client and PCMU (G.711 mu-law) helpers."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import struct
import time
from typing import Any
from urllib.parse import urlsplit
import uuid
import wave

MEDIA_OFFER = {
    "type": "audio",
    "format": "PCMU",
    "channels": ["external"],
    "rate": 8000,
}
SAMPLE_RATE = 8000
FRAME_MS = 200
FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000  # 1600 bytes per 200 ms PCMU frame
PCMU_SILENCE = bytes([0xFF])
MAX_MESSAGE_BYTES = 65535
MAX_WAV_BYTES = 10 * 1024 * 1024
MAX_CALLER_SECONDS = 60.0
NON_SILENT_RMS_THRESHOLD = 300.0
DURATION_PATTERN = re.compile(r"\APT\d+(?:\.\d+)?S\Z")
SERVER_MESSAGE_TYPES = frozenset(
    {"opened", "pong", "pause", "resume", "event", "disconnect", "closed"}
)
DISCONNECT_REASONS = frozenset({"completed", "unauthorized", "error", "rejected"})
SAFE_ENTITY_TYPES = frozenset({"barge_in", "playback-started", "playback-completed"})


def _build_ulaw_decode_table() -> tuple[int, ...]:
    table: list[int] = []
    for byte_val in range(256):
        u = (~byte_val) & 0xFF
        sign = u & 0x80
        exponent = (u >> 4) & 0x07
        mantissa = u & 0x0F
        sample = ((mantissa << 3) + 0x84) << exponent
        sample -= 0x84
        table.append(-sample if sign else sample)
    return tuple(table)


_ULAW_DECODE_TABLE = _build_ulaw_decode_table()


def _encode_ulaw_sample(sample: int) -> int:
    bias = 0x84
    clip = 32635
    sign = 0x80 if sample < 0 else 0
    magnitude = -sample if sample < 0 else sample
    if magnitude > clip:
        magnitude = clip
    magnitude += bias
    exponent = 7
    mask = 0x4000
    while exponent > 0 and not (magnitude & mask):
        exponent -= 1
        mask >>= 1
    mantissa = (magnitude >> (exponent + 3)) & 0x0F
    return (~(sign | (exponent << 4) | mantissa)) & 0xFF


def encode_pcmu(pcm16: bytes) -> bytes:
    """Encode little-endian 16-bit signed PCM mono bytes to G.711 mu-law (PCMU)."""
    if len(pcm16) % 2 != 0:
        raise ValueError("PCM16 audio must have an even byte length.")
    count = len(pcm16) // 2
    samples = struct.unpack(f"<{count}h", pcm16)
    return bytes(_encode_ulaw_sample(sample) for sample in samples)


def decode_pcmu(pcmu: bytes) -> bytes:
    """Decode G.711 mu-law (PCMU) bytes to little-endian 16-bit signed PCM."""
    samples = [_ULAW_DECODE_TABLE[byte_val] for byte_val in pcmu]
    return struct.pack(f"<{len(samples)}h", *samples)


def _resample_to_8k(samples: list[int], source_rate: int) -> list[int]:
    if source_rate == SAMPLE_RATE:
        return samples
    if not samples:
        return []
    target_count = max(1, int(round(len(samples) * SAMPLE_RATE / source_rate)))
    ratio = source_rate / SAMPLE_RATE
    output: list[int] = []
    if ratio >= 1.5:
        # Boxcar average over each source window to reduce aliasing when downsampling.
        for idx in range(target_count):
            start = int(idx * ratio)
            end = min(len(samples), max(start + 1, int((idx + 1) * ratio)))
            output.append(sum(samples[start:end]) // (end - start))
    else:
        max_index = len(samples) - 1
        for idx in range(target_count):
            position = idx * ratio
            left = min(max_index, int(position))
            right = min(max_index, left + 1)
            fraction = position - left
            value = samples[left] * (1.0 - fraction) + samples[right] * fraction
            output.append(max(-32768, min(32767, int(round(value)))))
    return output


def load_wav_as_pcmu(path: Path) -> bytes:
    """Read a PCM16 WAV file and convert it to 8 kHz mono PCMU bytes."""
    resolved = Path(path)
    if not resolved.is_file():
        raise ValueError(f"Audio WAV file does not exist: {resolved}")
    size = resolved.stat().st_size
    if size > MAX_WAV_BYTES:
        raise ValueError(f"Audio WAV file exceeds the {MAX_WAV_BYTES} byte limit.")
    with wave.open(str(resolved), "rb") as wav:
        channels = wav.getnchannels()
        sample_width = wav.getsampwidth()
        rate = wav.getframerate()
        frame_count = wav.getnframes()
        if channels not in (1, 2):
            raise ValueError("Audio WAV file must be mono or stereo.")
        if sample_width != 2:
            raise ValueError("Audio WAV file must use 16-bit signed PCM samples.")
        if rate <= 0:
            raise ValueError("Audio WAV file has an invalid sample rate.")
        duration_seconds = frame_count / rate
        if duration_seconds > MAX_CALLER_SECONDS:
            raise ValueError(f"Audio WAV duration exceeds the {int(MAX_CALLER_SECONDS)} second limit.")
        raw = wav.readframes(frame_count)
    total_samples = len(raw) // 2
    unpacked = struct.unpack(f"<{total_samples}h", raw)
    if channels == 2:
        mono = [(unpacked[i] + unpacked[i + 1]) // 2 for i in range(0, len(unpacked) - 1, 2)]
    else:
        mono = list(unpacked)
    resampled = _resample_to_8k(mono, rate)
    return bytes(_encode_ulaw_sample(sample) for sample in resampled)


def save_pcm16_wav(path: Path, pcm16: bytes, sample_rate: int = SAMPLE_RATE) -> None:
    """Save mono 16-bit PCM bytes as a standard WAV file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(target), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm16)


def non_silent_duration_ms(pcm16: bytes, sample_rate: int = SAMPLE_RATE) -> int:
    """Return milliseconds of 20 ms windows whose RMS exceeds the silence threshold."""
    window_samples = max(1, sample_rate // 50)  # 20 ms -> 160 samples at 8 kHz
    window_bytes = window_samples * 2
    active_windows = 0
    for offset in range(0, len(pcm16) - window_bytes + 1, window_bytes):
        samples = struct.unpack(f"<{window_samples}h", pcm16[offset : offset + window_bytes])
        rms = math.sqrt(sum(s * s for s in samples) / window_samples)
        if rms >= NON_SILENT_RMS_THRESHOLD:
            active_windows += 1
    return active_windows * 20


def format_duration(samples: int) -> str:
    if samples <= 0:
        return "PT0S"
    return f"PT{samples / SAMPLE_RATE:.6f}".rstrip("0").rstrip(".") + "S"


def validate_uuid(value: str, label: str) -> str:
    try:
        parsed = uuid.UUID(value.strip())
    except (AttributeError, ValueError) as exc:
        raise ValueError(f"{label} must be a valid UUID.") from exc
    return str(parsed)


def validate_api_key(value: str | None, env_name: str = "FOUNDRY_API_KEY") -> str:
    if not value or not value.strip():
        raise ValueError(
            f"Set {env_name} to an active Foundry account key before running connect."
        )
    key = value.strip()
    if len(key) > 1024 or any(ord(ch) < 33 or ord(ch) > 126 for ch in key):
        raise ValueError(f"{env_name} must contain printable non-whitespace ASCII characters.")
    return key


@dataclass(frozen=True)
class AudioHookIdentity:
    organization_id: str
    conversation_id: str
    session_id: str
    correlation_id: str
    participant_id: str

    @classmethod
    def create(
        cls,
        organization_id: str | None = None,
        conversation_id: str | None = None,
        session_id: str | None = None,
        correlation_id: str | None = None,
        participant_id: str | None = None,
    ) -> "AudioHookIdentity":
        return cls(
            organization_id=validate_uuid(organization_id, "Organization ID") if organization_id else str(uuid.uuid4()),
            conversation_id=validate_uuid(conversation_id, "Conversation ID") if conversation_id else str(uuid.uuid4()),
            session_id=validate_uuid(session_id, "Session ID") if session_id else str(uuid.uuid4()),
            correlation_id=validate_uuid(correlation_id, "Correlation ID") if correlation_id else str(uuid.uuid4()),
            participant_id=validate_uuid(participant_id, "Participant ID") if participant_id else str(uuid.uuid4()),
        )

    def handshake_headers(self, api_key: str) -> dict[str, str]:
        return {
            "X-API-KEY": api_key,
            "Audiohook-Organization-Id": self.organization_id,
            "Audiohook-Correlation-Id": self.correlation_id,
            "Audiohook-Session-Id": self.session_id,
            "Audiohook-Retry-Attempt": "0",
        }

    def redacted_handshake_headers(self) -> dict[str, str]:
        return {
            "X-API-KEY": "<redacted>",
            "Audiohook-Organization-Id": self.organization_id,
            "Audiohook-Correlation-Id": self.correlation_id,
            "Audiohook-Session-Id": self.session_id,
            "Audiohook-Retry-Attempt": "0",
        }

    def open_message(self, language: str = "en-US") -> dict[str, Any]:
        return {
            "version": "2",
            "type": "open",
            "seq": 1,
            "serverseq": 0,
            "id": self.session_id,
            "position": "PT0S",
            "parameters": {
                "organizationId": self.organization_id,
                "conversationId": self.conversation_id,
                "participant": {"id": self.participant_id},
                "media": [MEDIA_OFFER],
                "language": language,
            },
        }

    def to_dict(self) -> dict[str, str]:
        return {
            "organization_id": self.organization_id,
            "conversation_id": self.conversation_id,
            "session_id": self.session_id,
            "correlation_id": self.correlation_id,
            "participant_id": self.participant_id,
        }


def _finite_int(value: Any, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= 9007199254740991


def _parse_json_object(raw: str) -> dict[str, Any]:
    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key in AudioHook message.")
            result[key] = value
        return result

    def reject_constant(token: str) -> None:
        raise ValueError(f"Unsupported JSON constant: {token}")

    parsed = json.loads(raw, object_pairs_hook=unique_pairs, parse_constant=reject_constant)
    if not isinstance(parsed, dict):
        raise ValueError("AudioHook text message must be a JSON object.")
    return parsed


def _sanitize_event(direction: str, message: dict[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {"direction": direction}
    for key in ("type", "seq", "serverseq", "clientseq"):
        value = message.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            safe[key] = value
    position = message.get("position")
    if isinstance(position, str) and DURATION_PATTERN.match(position):
        safe["position"] = position
    params = message.get("parameters")
    if isinstance(params, dict):
        if message.get("type") in ("open", "opened") and isinstance(params.get("media"), list):
            safe["media"] = params["media"] if params["media"] == [MEDIA_OFFER] else "<unsupported>"
        if "startPaused" in params and type(params["startPaused"]) is bool:
            safe["startPaused"] = params["startPaused"]
        if message.get("type") in ("close", "disconnect") and isinstance(params.get("reason"), str):
            safe["reason"] = params["reason"]
        if message.get("type") == "event" and isinstance(params.get("entities"), list):
            safe["entities"] = [
                item.get("type") if isinstance(item, dict) and item.get("type") in SAFE_ENTITY_TYPES else "other"
                for item in params["entities"][:16]
            ]
    return safe


def _validate_ws_uri(uri: str, allow_insecure_ws: bool) -> None:
    parsed = urlsplit(uri)
    allowed_schemes = ("wss", "ws") if allow_insecure_ws else ("wss",)
    if parsed.scheme not in allowed_schemes or not parsed.hostname:
        raise ValueError("AudioHook connection URI must use wss:// with a valid host.")
    if parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ValueError(
            "AudioHook connection URI must not include query parameters, fragments, or embedded credentials."
        )
    if not allow_insecure_ws and parsed.port not in (None, 443):
        raise ValueError("AudioHook connection URI only supports port 443.")


def _describe_handshake_error(status: int) -> str:
    hints = {
        400: (
            "Verify the dedicated /api/genesys/projects/<project>/.../genesys-audiohook path "
            "with no query parameters (do not append ?api-version=v1) and valid UUID Audiohook-* headers."
        ),
        401: (
            "Verify FOUNDRY_API_KEY contains an active key for this Foundry account and that "
            "local authentication (disableLocalAuth=false) is enabled."
        ),
        403: (
            "Verify the Foundry account permits account-key authentication (disableLocalAuth=false) "
            "and that Voice Agents / Genesys AudioHook ingress is enabled for the subscription."
        ),
        404: (
            "Verify the project name, agent name, and that the dedicated /api/genesys/projects/ "
            "route is available in this region."
        ),
        429: "The telephony ingress is busy or throttled; retry shortly.",
    }
    hint = hints.get(status, "Verify the Foundry project endpoint, account key, and Voice Agent configuration.")
    return f"Genesys AudioHook WebSocket handshake failed with HTTP {status}. {hint}"


async def run_audiohook_call(
    uri: str,
    api_key: str,
    *,
    identity: AudioHookIdentity | None = None,
    caller_pcmu: bytes = b"",
    language: str = "en-US",
    listen_seconds: float = 8.0,
    settle_seconds: float = 2.0,
    connect_timeout: float = 15.0,
    open_timeout: float = 15.0,
    pause_timeout: float = 30.0,
    ping_timeout: float = 10.0,
    close_timeout: float = 5.0,
    frame_interval: float = FRAME_MS / 1000.0,
    save_audio_wav: Path | None = None,
    allow_insecure_ws: bool = False,
) -> dict[str, Any]:
    """Connect to Foundry's Genesys AudioHook endpoint, exchange audio, and close cleanly."""
    _validate_ws_uri(uri, allow_insecure_ws=allow_insecure_ws)
    clean_key = validate_api_key(api_key)
    call_identity = identity or AudioHookIdentity.create()

    try:
        import aiohttp
    except ImportError as exc:
        raise RuntimeError(
            "Live AudioHook WebSocket connections require aiohttp. "
            "Install dependencies with: pip install -r requirements.txt"
        ) from exc

    client_seq = 0
    server_seq = 0
    last_ack = 0
    samples_sent = 0
    paused = False
    events: list[dict[str, Any]] = []
    ready_ms: float | None = None
    ping_ms: float | None = None
    ping_seq: int | None = None
    ping_sent_at: float | None = None
    close_seq: int | None = None
    server_disconnect_reason: str | None = None
    protocol_closed = False
    caller_frames_sent = 0
    caller_bytes_sent = 0
    agent_frames_received = 0
    agent_bytes_received = 0
    agent_non_silent_ms = 0
    last_agent_speech_at: float | None = None
    agent_pcm_chunks: list[bytes] = []

    opened_event = asyncio.Event()
    pong_event = asyncio.Event()
    closed_event = asyncio.Event()
    disconnect_event = asyncio.Event()
    unpaused_event = asyncio.Event()
    unpaused_event.set()
    send_lock = asyncio.Lock()

    async def wait_any(
        events_to_watch: tuple[asyncio.Event, ...],
        reader_task: asyncio.Task[None],
        timeout: float | None = None,
    ) -> bool:
        if any(event.is_set() for event in events_to_watch) or reader_task.done():
            return True
        waiters = [asyncio.create_task(event.wait()) for event in events_to_watch]
        try:
            done, _ = await asyncio.wait(
                {*waiters, reader_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            return bool(done)
        finally:
            for waiter in waiters:
                if not waiter.done():
                    waiter.cancel()
                    try:
                        await waiter
                    except asyncio.CancelledError:
                        pass

    async def wait_for_event(target: asyncio.Event, reader_task: asyncio.Task[None], timeout: float) -> None:
        watched = (target,) if target is closed_event else (target, disconnect_event)
        completed = await wait_any(watched, reader_task, timeout=timeout)
        if not completed:
            raise asyncio.TimeoutError()
        if reader_task.done():
            reader_task.result()
            if not target.is_set():
                raise RuntimeError("Genesys AudioHook WebSocket closed before expected protocol message.")

    async def send_control(ws: Any, msg_type: str, parameters: dict[str, Any]) -> None:
        nonlocal client_seq, ping_seq, ping_sent_at, close_seq
        async with send_lock:
            client_seq += 1
            # A reply can arrive while send_str is draining its write buffer.
            if msg_type == "ping":
                ping_seq = client_seq
                ping_sent_at = time.monotonic()
            elif msg_type == "close":
                close_seq = client_seq
            envelope = {
                "version": "2",
                "type": msg_type,
                "seq": client_seq,
                "serverseq": server_seq,
                "id": call_identity.session_id,
                "position": format_duration(samples_sent),
                "parameters": parameters,
            }
            events.append(_sanitize_event("out", envelope))
            await ws.send_str(json.dumps(envelope, separators=(",", ":")))

    async def reader(ws: Any, open_sent_at: float) -> None:
        nonlocal server_seq, last_ack, paused, ready_ms, ping_ms, ping_sent_at
        nonlocal server_disconnect_reason, protocol_closed
        nonlocal agent_frames_received, agent_bytes_received, agent_non_silent_ms, last_agent_speech_at
        pending_pcm = b""
        window_bytes = (SAMPLE_RATE // 50) * 2
        async for frame in ws:
            if frame.type == aiohttp.WSMsgType.BINARY:
                if frame.data:
                    agent_frames_received += 1
                    agent_bytes_received += len(frame.data)
                    pcm_chunk = decode_pcmu(frame.data)
                    analysis = pending_pcm + pcm_chunk
                    end = len(analysis) - len(analysis) % window_bytes
                    pending_pcm = analysis[end:]
                    chunk_active_ms = non_silent_duration_ms(analysis[:end])
                    if chunk_active_ms > 0:
                        agent_non_silent_ms += chunk_active_ms
                        last_agent_speech_at = time.monotonic()
                    if save_audio_wav is not None:
                        agent_pcm_chunks.append(pcm_chunk)
                continue
            if frame.type == aiohttp.WSMsgType.ERROR:
                raise RuntimeError("Genesys AudioHook WebSocket transport failed.")
            if frame.type != aiohttp.WSMsgType.TEXT:
                continue
            if len(frame.data.encode("utf-8")) > MAX_MESSAGE_BYTES:
                raise RuntimeError("AudioHook peer exceeded the 64 KiB message limit.")
            message = _parse_json_object(frame.data)
            kind = message.get("type")
            params = message.get("parameters")
            seq = message.get("seq")
            ack = message.get("clientseq")
            if (
                message.get("version") != "2"
                or message.get("id") != call_identity.session_id
                or not _finite_int(seq, 1)
                or seq != server_seq + 1
                or not _finite_int(ack)
                or not (last_ack <= ack <= client_seq)
                or not isinstance(params, dict)
                or not isinstance(kind, str)
                or kind not in SERVER_MESSAGE_TYPES
            ):
                raise RuntimeError("Received an invalid AudioHook v2 control envelope from server.")
            server_seq = seq
            last_ack = ack
            events.append(_sanitize_event("in", message))

            if kind == "opened":
                if opened_event.is_set() or ack < 1 or params.get("media") != [MEDIA_OFFER]:
                    raise RuntimeError("Server did not negotiate the offered PCMU 8 kHz mono format.")
                if "startPaused" in params and type(params["startPaused"]) is not bool:
                    raise RuntimeError("Server sent an invalid startPaused value.")
                paused = bool(params.get("startPaused", False))
                if paused:
                    unpaused_event.clear()
                    await send_control(ws, "paused", {})
                else:
                    unpaused_event.set()
                ready_ms = round((time.monotonic() - open_sent_at) * 1000.0, 1)
                opened_event.set()
            elif kind == "pong":
                if ping_sent_at is None or ping_seq is None or ack < ping_seq:
                    raise RuntimeError("Received an unexpected AudioHook pong acknowledgement.")
                ping_ms = round((time.monotonic() - ping_sent_at) * 1000.0, 1)
                ping_sent_at = None
                pong_event.set()
            elif kind == "pause":
                paused = True
                unpaused_event.clear()
                await send_control(ws, "paused", {})
            elif kind == "resume":
                paused = False
                unpaused_event.set()
                await send_control(ws, "resumed", {})
            elif kind == "disconnect":
                reason = params.get("reason")
                if not isinstance(reason, str) or reason not in DISCONNECT_REASONS:
                    raise RuntimeError("Server sent an invalid AudioHook disconnect reason.")
                server_disconnect_reason = reason
                disconnect_event.set()
            elif kind == "closed":
                if close_seq is None or ack < close_seq:
                    raise RuntimeError("Received AudioHook closed without a matching close request.")
                protocol_closed = True
                closed_event.set()
                return

    async def send_pcmu_frames(ws: Any, payload: bytes, reader_task: asyncio.Task[None]) -> None:
        nonlocal samples_sent, caller_frames_sent, caller_bytes_sent
        offset = 0
        while offset < len(payload) and not disconnect_event.is_set() and not closed_event.is_set():
            if reader_task.done():
                reader_task.result()
                return
            while paused:
                if not await wait_any(
                    (unpaused_event, disconnect_event, closed_event), reader_task, timeout=pause_timeout
                ):
                    raise RuntimeError("Timed out waiting for AudioHook resume while playback was paused.")
                if reader_task.done():
                    reader_task.result()
                    return
                if disconnect_event.is_set() or closed_event.is_set():
                    return
            chunk = payload[offset : offset + FRAME_BYTES]
            if len(chunk) < FRAME_BYTES:
                chunk = chunk + (PCMU_SILENCE * (FRAME_BYTES - len(chunk)))
            async with send_lock:
                if paused or disconnect_event.is_set() or closed_event.is_set():
                    continue
                await ws.send_bytes(chunk)
                samples_sent += len(chunk)
                caller_frames_sent += 1
                caller_bytes_sent += len(chunk)
            offset += FRAME_BYTES
            if frame_interval > 0:
                stopped = await wait_any((disconnect_event, closed_event), reader_task, timeout=frame_interval)
                if stopped:
                    if reader_task.done():
                        reader_task.result()
                    return

    headers = call_identity.handshake_headers(clean_key)
    client_timeout = aiohttp.ClientTimeout(total=None, connect=connect_timeout, sock_connect=connect_timeout)
    ws_timeout = aiohttp.ClientWSTimeout(ws_receive=None, ws_close=close_timeout)

    # ws_connect follows HTTP redirects by default. Stop before forwarding X-API-KEY.
    async def reject_redirect(session: Any, context: Any, params: Any) -> None:
        raise RuntimeError("Refusing a redirect during the AudioHook WebSocket handshake.")

    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(reject_redirect)
    async with aiohttp.ClientSession(
        trace_configs=[trace],
        timeout=client_timeout,
        cookie_jar=aiohttp.DummyCookieJar(),
    ) as http_session:
        try:
            ws = await asyncio.wait_for(
                http_session.ws_connect(
                    uri,
                    headers=headers,
                    max_msg_size=MAX_MESSAGE_BYTES,
                    autoping=True,
                    timeout=ws_timeout,
                ),
                timeout=connect_timeout,
            )
        except aiohttp.WSServerHandshakeError as exc:
            raise RuntimeError(_describe_handshake_error(exc.status)) from None
        except (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError, OSError):
            raise RuntimeError(
                "Genesys AudioHook WebSocket connection did not complete. "
                "Check the endpoint host, network connectivity, and TLS access."
            ) from None

        reader_task: asyncio.Task[None] | None = None
        try:
            open_sent_at = time.monotonic()
            reader_task = asyncio.create_task(reader(ws, open_sent_at))

            # 1. AudioHook v2 open -> opened
            await send_control(
                ws,
                "open",
                call_identity.open_message(language=language)["parameters"],
            )
            await wait_for_event(opened_event, reader_task, open_timeout)

            # 2. AudioHook v2 ping -> pong
            if not disconnect_event.is_set() and not closed_event.is_set():
                await send_control(ws, "ping", {})
                await wait_for_event(pong_event, reader_task, ping_timeout)

            # 3. Stream caller audio (if provided) and keep continuous PCMU silence flowing so server VAD triggers.
            if caller_pcmu and not disconnect_event.is_set() and not closed_event.is_set():
                await send_pcmu_frames(ws, caller_pcmu, reader_task)

            # Greeting audio received during caller playback cannot settle the final turn.
            speech_before_listen_ms = agent_non_silent_ms
            if listen_seconds > 0 and not disconnect_event.is_set() and not closed_event.is_set():
                listen_deadline = time.monotonic() + listen_seconds
                silence_frame = PCMU_SILENCE * FRAME_BYTES
                while (
                    time.monotonic() < listen_deadline
                    and not disconnect_event.is_set()
                    and not closed_event.is_set()
                ):
                    if reader_task.done():
                        reader_task.result()
                        break
                    if (
                        agent_non_silent_ms - speech_before_listen_ms >= 200
                        and last_agent_speech_at is not None
                        and (time.monotonic() - last_agent_speech_at) >= settle_seconds
                    ):
                        break
                    if not paused:
                        async with send_lock:
                            if not paused and not disconnect_event.is_set() and not closed_event.is_set():
                                await ws.send_bytes(silence_frame)
                                samples_sent += len(silence_frame)
                                caller_frames_sent += 1
                                caller_bytes_sent += len(silence_frame)
                    step = min(frame_interval, max(0.01, listen_deadline - time.monotonic()))
                    if step > 0:
                        stopped = await wait_any((disconnect_event, closed_event), reader_task, timeout=step)
                        if stopped:
                            if reader_task.done():
                                reader_task.result()
                            break

            # 4. Graceful AudioHook close -> closed
            if not closed_event.is_set():
                if reader_task.done():
                    reader_task.result()
                    raise RuntimeError("Genesys AudioHook WebSocket closed before expected protocol message.")
                await send_control(ws, "close", {"reason": "end"})
                await wait_for_event(closed_event, reader_task, close_timeout)

            if reader_task is not None:
                await asyncio.wait_for(reader_task, timeout=close_timeout)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            if reader_task is not None and reader_task.done() and not reader_task.cancelled():
                reader_task.result()
            raise RuntimeError("Timed out waiting for a Genesys AudioHook protocol response.") from exc
        finally:
            if reader_task is not None and not reader_task.done():
                reader_task.cancel()
                try:
                    await reader_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            if not ws.closed:
                await ws.close()

    saved_path: str | None = None
    if save_audio_wav is not None and agent_pcm_chunks:
        save_pcm16_wav(save_audio_wav, b"".join(agent_pcm_chunks))
        saved_path = str(save_audio_wav)

    return {
        "connection_uri": uri,
        "identity": call_identity.to_dict(),
        "websocket_connected": True,
        "http_status": 101,
        "protocol": {
            "opened": opened_event.is_set(),
            "ready_ms": ready_ms,
            "ping_ms": ping_ms,
            "server_disconnect_reason": server_disconnect_reason,
            "closed": protocol_closed,
            "events": events,
        },
        "media": {
            "caller_frames_sent": caller_frames_sent,
            "caller_bytes_sent": caller_bytes_sent,
            "caller_duration_ms": round(caller_bytes_sent / (SAMPLE_RATE / 1000.0), 1),
            "agent_frames_received": agent_frames_received,
            "agent_bytes_received": agent_bytes_received,
            "agent_duration_ms": round(agent_bytes_received / (SAMPLE_RATE / 1000.0), 1),
            "agent_non_silent_ms": agent_non_silent_ms,
            "listen_non_silent_ms": agent_non_silent_ms - speech_before_listen_ms,
            "saved_audio_wav": saved_path,
        },
    }
