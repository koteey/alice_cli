#!/usr/bin/env python3
"""Console client for Alice (UniProxy) text + voice (Ogg Opus TTS) responses."""

import argparse
import base64
import datetime
import json
import os
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import time
import uuid
from pathlib import Path

DEFAULT_HOST = "uniproxy.alice.yandex.net"
DEFAULT_PORT = 443
DEFAULT_PATH = "/uni.ws"
DEFAULT_CONFIG_PATH = Path(__file__).with_name("alice_config.json")


class RawWebSocket:
    """Minimal RFC 6455 WebSocket client over TLS using Python stdlib only."""

    def __init__(self, host: str, port: int, path: str, timeout: float = 15.0) -> None:
        ctx = ssl.create_default_context()
        raw_sock = socket.create_connection((host, port), timeout=timeout)
        self.sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        self.sock.settimeout(timeout)
        self._buf = bytearray()
        self._handshake(host, path)

    def _handshake(self, host: str, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        while b"\r\n\r\n" not in self._buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("EOF during WebSocket handshake")
            self._buf.extend(chunk)
        sep = self._buf.index(b"\r\n\r\n")
        header_block = bytes(self._buf[:sep]).decode("latin-1")
        del self._buf[: sep + 4]
        status_line = header_block.split("\r\n", 1)[0]
        if "101" not in status_line:
            raise ConnectionError(f"WebSocket handshake failed: {status_line}")

    def _send_frame(self, opcode: int, data: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x80 | opcode])
        length = len(data)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def send_binary(self, data: bytes) -> None:
        self._send_frame(0x2, data)

    def send_pong(self, payload: bytes = b"") -> None:
        self._send_frame(0xA, payload)

    def _read_exact(self, count: int) -> bytes:
        while len(self._buf) < count:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise EOFError("WebSocket connection closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:count])
        del self._buf[:count]
        return out

    def recv_frame(self) -> tuple[int, bytes]:
        b1, b2 = self._read_exact(2)
        opcode = b1 & 0x0F
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        if b2 & 0x80:
            mask = self._read_exact(4)
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self._read_exact(length)))
        else:
            payload = self._read_exact(length)
        return opcode, payload

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def load_config(path: Path) -> dict:
    if not path.exists():
        raise FileNotFoundError(
            f"Файл конфигурации не найден: {path}\n"
            "Запусти fetch_config.bat (Windows) или fetch_config.sh (Linux/macOS), "
            "чтобы автоматически выгрузить данные с колонки."
        )
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    if os.environ.get("ALICE_OAUTH_TOKEN"):
        cfg["oauth_token"] = os.environ["ALICE_OAUTH_TOKEN"]
    if os.environ.get("ALICE_DEVICE_ID"):
        cfg["device_id"] = os.environ["ALICE_DEVICE_ID"]

    required = ("auth_token", "oauth_token", "device_id", "device_model", "app_id", "app_version")
    missing = [k for k in required if not cfg.get(k)]
    if missing:
        raise ValueError(
            f"В {path} не хватает обязательных полей: {', '.join(missing)}. "
            "Перегенерируй конфиг через fetch_config.bat / fetch_config.sh."
        )
    return cfg


def build_application(cfg: dict) -> dict:
    return {
        "app_id": cfg["app_id"],
        "app_version": cfg["app_version"],
        "os_version": cfg.get("os_version", "1.0"),
        "platform": cfg.get("platform", "Linux"),
        "device_manufacturer": cfg.get("device_manufacturer", "Yandex"),
        "device_model": cfg["device_model"],
        "device_id": cfg["device_id"],
        "lang": cfg.get("lang", "ru-RU"),
        "timezone": cfg.get("timezone", "Europe/Moscow"),
        "client_time": datetime.datetime.now().strftime("%Y%m%dT%H%M%S"),
        "timestamp": str(int(time.time())),
    }


def _pb_varint_raw(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | 0x80 if n else b)
        if not n:
            return bytes(out)


def _pb_varint(field: int, val: int) -> bytes:
    return _pb_varint_raw((field << 3) | 0) + _pb_varint_raw(val)


def _pb_bytes(field: int, data: bytes) -> bytes:
    return _pb_varint_raw((field << 3) | 2) + _pb_varint_raw(len(data)) + data


def _pb_str(field: int, s: str) -> bytes:
    return _pb_bytes(field, s.encode("utf-8"))


def _pb_read_varint(b: bytes, i: int) -> tuple[int | None, int]:
    val = shift = 0
    while i < len(b):
        byte = b[i]
        i += 1
        val |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return val, i
        shift += 7
    return None, i


def _pb_parse_raw(b: bytes) -> list[tuple[int, int, object]]:
    i = 0
    out: list[tuple[int, int, object]] = []
    while i < len(b):
        tag, i = _pb_read_varint(b, i)
        if not tag:
            break
        f, w = tag >> 3, tag & 7
        if w == 0:
            v, i = _pb_read_varint(b, i)
            if v is None:
                break
            out.append((f, w, v))
        elif w == 2:
            ln, i = _pb_read_varint(b, i)
            if ln is None or i + ln > len(b):
                break
            out.append((f, w, b[i : i + ln]))
            i += ln
        elif w == 5:
            out.append((f, w, b[i : i + 4]))
            i += 4
        elif w == 1:
            out.append((f, w, b[i : i + 8]))
            i += 8
        else:
            break
    return out


def _decode_pro_response(raw: bytes) -> tuple[str, bool]:
    """Extract full UTF-8 text and is_final flag from DeferredAliceResponse.serialized_response."""
    is_final = False
    full_text = ""
    for f, w, v in _pb_parse_raw(raw):
        if f == 4 and w == 0 and v == 1:
            is_final = True
        if f == 1 and w == 2 and isinstance(v, bytes):
            for sf, sw, sv in _pb_parse_raw(v):
                if sf == 1 and sw == 2 and isinstance(sv, bytes):
                    txt = sv.decode("utf-8", "replace").strip()
                    if txt:
                        full_text = txt
                elif sf == 4 and sw == 2 and isinstance(sv, bytes) and not full_text:
                    # Fallback: simple_text card (field 2 inside card)
                    for cf, cw, cv in _pb_parse_raw(sv):
                        if cf == 2 and cw == 2 and isinstance(cv, bytes):
                            txt = cv.decode("utf-8", "replace").strip()
                            if txt:
                                full_text = txt
    return full_text, is_final


def _build_client_info_pb(cfg: dict, client_uuid: str) -> bytes:
    now = datetime.datetime.now()
    return (
        _pb_str(1, cfg["app_id"])
        + _pb_str(2, cfg["app_version"])
        + _pb_str(3, "1.0")
        + _pb_str(4, cfg.get("platform", "Linux"))
        + _pb_str(5, client_uuid)
        + _pb_str(6, cfg["device_id"])
        + _pb_str(7, cfg.get("lang", "ru-RU"))
        + _pb_str(8, now.strftime("%Y%m%dT%H%M%S"))
        + _pb_str(9, cfg.get("timezone", "Europe/Moscow"))
        + _pb_str(10, str(int(time.time())))
        + _pb_str(11, cfg["device_model"])
        + _pb_str(12, cfg.get("device_manufacturer", "Yandex"))
        + _pb_str(19, cfg.get("firmware", "0.369.1.50.4794663100.20261021.160"))
        + _pb_varint(23, 1)
    )


class AliceClient:
    """UniProxy client with automatic reconnect on dropped TLS/WebSocket connections."""

    def __init__(self, cfg: dict, voice: str, pro: bool = False) -> None:
        self.cfg = cfg
        self.voice = voice
        self.pro = pro
        self.uuid = cfg.get("uuid") or uuid.uuid4().hex
        self.prev_req_id: str | None = None
        self.sequence_number: int = 1
        self.last_directives: list[dict] = []
        self.ws: RawWebSocket | None = None

    def connect(self, max_retries: int = 3) -> None:
        last_err: Exception | None = None
        for attempt in range(max_retries):
            self.close()
            try:
                ws = RawWebSocket(DEFAULT_HOST, DEFAULT_PORT, DEFAULT_PATH, timeout=15.0)
                if self.pro:
                    app_pb = _build_client_info_pb(self.cfg, self.uuid)
                    hdr = _pb_str(1, str(uuid.uuid4())) + _pb_varint(4, 1)
                    sync = (
                        _pb_str(1, self.cfg["oauth_token"])
                        + _pb_str(2, self.cfg["auth_token"])
                        + _pb_bytes(3, app_pb)
                    )
                    ws.send_binary(b"AAPI" + _pb_bytes(1, _pb_bytes(1, hdr) + _pb_bytes(5, sync)))
                    self.ws = ws
                    return

                sync_payload = {
                    "auth_token": self.cfg["auth_token"],
                    "oauth_token": self.cfg["oauth_token"],
                    "uuid": self.uuid,
                    "vins": {"application": build_application(self.cfg)},
                    "format": "audio/opus",
                    "voice": self.voice,
                }
                if self.cfg.get("supported_features"):
                    sync_payload["supported_features"] = self.cfg["supported_features"]

                ws.send_text(
                    json.dumps(
                        {
                            "event": {
                                "header": {
                                    "namespace": "System",
                                    "name": "SynchronizeState",
                                    "messageId": str(uuid.uuid4()),
                                },
                                "payload": sync_payload,
                            }
                        }
                    )
                )
                self.ws = ws
                return
            except (ssl.SSLError, OSError, EOFError, ConnectionError, TimeoutError) as exc:
                last_err = exc
                if attempt + 1 < max_retries:
                    time.sleep(1.0)
        raise ConnectionError(f"Не удалось подключиться после {max_retries} попыток: {last_err}") from last_err

    def close(self) -> None:
        if self.ws is not None:
            self.ws.close()
            self.ws = None

    def _query_once(self, text: str, voice_session: bool) -> tuple[str, bytes]:
        if self.ws is None:
            self.connect()
        assert self.ws is not None

        app = build_application(self.cfg)
        exps = {e: "1" for e in self.cfg.get("experiments", [])}
        req_id = str(uuid.uuid4())
        req_header: dict[str, object] = {
            "request_id": req_id,
            "sequence_number": self.sequence_number,
        }
        if self.prev_req_id:
            req_header["prev_req_id"] = self.prev_req_id

        req_payload = {
            "header": req_header,
            "request": {
                "event": {"type": "text_input", "text": text},
                "voice_session": voice_session,
            },
            "application": app,
        }
        if exps:
            req_payload["request"]["experiments"] = exps

        self.ws.send_text(
            json.dumps(
                {
                    "event": {
                        "header": {
                            "namespace": "Vins",
                            "name": "TextInput",
                            "messageId": str(uuid.uuid4()),
                        },
                        "payload": req_payload,
                    }
                }
            )
        )
        self.prev_req_id = req_id
        self.sequence_number += 1

        answer_text = ""
        audio_chunks: list[bytes] = []
        got_vins = False

        while True:
            try:
                opcode, payload = self.ws.recv_frame()
            except (TimeoutError, socket.timeout):
                if got_vins:
                    break
                raise

            if opcode == 8:
                if got_vins:
                    break
                raise EOFError("Server closed WebSocket before response")
            if opcode == 9:
                self.ws.send_pong(payload)
                continue
            if opcode == 2:
                if len(payload) > 4:
                    audio_chunks.append(payload[4:])
                continue
            if opcode != 1:
                continue

            msg = json.loads(payload.decode("utf-8", "replace"))
            directive = msg.get("directive")
            if directive:
                name = directive.get("header", {}).get("name")
                if name == "InvalidAuth":
                    raise RuntimeError(f"UniProxy auth error: {directive}")
                if name == "VinsResponse":
                    v_payload = directive.get("payload") or {}
                    resp = v_payload.get("response") or {}
                    answer_text = (resp.get("card") or {}).get("text", "")
                    if not answer_text:
                        cards = resp.get("cards") or []
                        if cards:
                            answer_text = (cards[0] or {}).get("text", "")
                    voice_resp = v_payload.get("voice_response") or {}
                    speech_text = ((voice_resp.get("output_speech") or {}).get("text") or "").strip()
                    if not answer_text:
                        answer_text = speech_text
                    if not answer_text:
                        dirs = [d.get("name") for d in (resp.get("directives") or []) if isinstance(d, dict) and d.get("name")]
                        if dirs:
                            answer_text = f"[директива: {', '.join(dirs)}]"
                    got_vins = True
                    if not voice_session or not speech_text:
                        break

            streamctrl = msg.get("streamcontrol")
            if streamctrl and streamctrl.get("action") == 0 and got_vins:
                break

        return answer_text, b"".join(audio_chunks)

    def _tts_once(self, text: str) -> bytes:
        if self.ws is None:
            self.connect()
        assert self.ws is not None

        self.ws.send_text(
            json.dumps(
                {
                    "event": {
                        "header": {
                            "namespace": "TTS",
                            "name": "Generate",
                            "messageId": str(uuid.uuid4()),
                        },
                        "payload": {
                            "text": text,
                            "format": "audio/opus",
                            "voice": self.voice,
                            "lang": self.cfg.get("lang", "ru-RU"),
                            "emotion": "neutral",
                        },
                    }
                }
            )
        )

        audio_chunks: list[bytes] = []
        got_speak = False

        while True:
            try:
                opcode, payload = self.ws.recv_frame()
            except (TimeoutError, socket.timeout):
                if got_speak and audio_chunks:
                    break
                raise

            if opcode == 8:
                if got_speak and audio_chunks:
                    break
                raise EOFError("Server closed WebSocket before TTS completed")
            if opcode == 9:
                self.ws.send_pong(payload)
                continue
            if opcode == 2:
                if len(payload) > 4:
                    audio_chunks.append(payload[4:])
                continue
            if opcode != 1:
                continue

            msg = json.loads(payload.decode("utf-8", "replace"))
            directive = msg.get("directive")
            if directive:
                name = directive.get("header", {}).get("name")
                if name == "InvalidAuth":
                    raise RuntimeError(f"UniProxy auth error: {directive}")
                if name == "Speak":
                    got_speak = True

            streamctrl = msg.get("streamcontrol")
            if streamctrl and streamctrl.get("action") == 0 and got_speak:
                break

        return b"".join(audio_chunks)

    def _run_with_reconnect(self, fn, max_retries: int = 2):
        last_err: Exception | None = None
        for attempt in range(max_retries + 1):
            try:
                return fn()
            except (ssl.SSLError, OSError, EOFError, ConnectionError, TimeoutError) as exc:
                last_err = exc
                self.close()
                if attempt < max_retries:
                    print("[переподключение к серверу...]")
                    self.connect()
        raise RuntimeError(f"Не удалось выполнить запрос после {max_retries + 1} попыток: {last_err}") from last_err

    def _query_pro_once(self, text: str, voice_session: bool) -> tuple[str, bytes]:
        if self.ws is None:
            self.connect()
        assert self.ws is not None

        req_id = str(uuid.uuid4())
        msg_id = str(uuid.uuid4())
        app_pb = _build_client_info_pb(self.cfg, self.uuid)

        exps_pb = b"".join(
            _pb_bytes(1, _pb_str(1, e) + _pb_bytes(2, _pb_str(1, "1")))
            for e in self.cfg.get("experiments", [])
        )
        add_opts = _pb_str(1, self.cfg["oauth_token"])
        for feat in self.cfg.get("supported_features", []):
            add_opts += _pb_str(4, feat)
        add_opts += _pb_varint(23, 10)

        ev_inner = _pb_varint(1, 2) + _pb_str(5, text)
        req_body = (
            _pb_bytes(1, ev_inner)
            + (exps_pb and _pb_bytes(3, exps_pb) or b"")
            + _pb_bytes(5, add_opts)
            + _pb_varint(6, 1 if voice_session else 0)
            + _pb_str(14, "directive")
            + _pb_bytes(17, bytes.fromhex("12120801100118012001280130013801400148015200"))
        )
        req_hdr = (
            _pb_varint(1, 2)
            + _pb_varint(2, 3)
            + _pb_varint(3, self.sequence_number)
            + _pb_str(4, req_id)
            + _pb_str(5, self.cfg["device_id"])
        )
        alice_req = (
            _pb_bytes(2, app_pb)
            + _pb_bytes(3, req_body)
            + _pb_bytes(11, req_hdr)
            + _pb_str(13, self.cfg.get("firmware", "0.369.1.50.4794663100.20261021.160"))
            + _pb_str(18, self.cfg.get("lang", "ru-RU"))
        )
        ev_hdr = _pb_str(1, msg_id) + _pb_varint(4, self.sequence_number + 1) + _pb_str(8, req_id)
        self.ws.send_binary(b"AAPI" + _pb_bytes(1, _pb_bytes(1, ev_hdr) + _pb_bytes(2, alice_req)))
        self.prev_req_id = req_id
        self.sequence_number += 1

        answer_text = ""
        last_sr: bytes | None = None
        audio_chunks: list[bytes] = []
        got_response = False
        has_speak = False

        while True:
            try:
                opcode, payload = self.ws.recv_frame()
            except (TimeoutError, socket.timeout):
                if got_response:
                    break
                raise

            if opcode == 8:
                if got_response:
                    break
                raise EOFError("Server closed WebSocket before response")
            if opcode == 9:
                self.ws.send_pong(payload)
                continue
            if opcode == 2:
                if len(payload) > 4 and not payload.startswith(b"AAPI"):
                    audio_chunks.append(payload[4:])
                continue
            if opcode != 1:
                continue

            msg = json.loads(payload.decode("utf-8", "replace"))
            directive = msg.get("directive")
            if directive:
                name = directive.get("header", {}).get("name")
                dir_payload = directive.get("payload") or {}
                if name == "InvalidAuth":
                    raise RuntimeError(f"UniProxy auth error: {directive}")
                if name == "Speak":
                    has_speak = True
                if "serialized_response" in dir_payload:
                    last_sr = base64.b64decode(dir_payload["serialized_response"])
                    decoded_text, is_final = _decode_pro_response(last_sr)
                    if decoded_text:
                        answer_text = decoded_text
                    got_response = True
                    if is_final and not voice_session:
                        break
                elif name == "VinsResponse":
                    resp = dir_payload.get("response") or {}
                    self.last_directives = resp.get("directives") or []
                    card_txt = (resp.get("card") or {}).get("text", "")
                    if card_txt:
                        answer_text = card_txt
                        got_response = True
                    if not dir_payload.get("force_server_request") and not voice_session and card_txt:
                        break
                elif name == "EventException":
                    err = (dir_payload.get("error") or {}).get("message", str(dir_payload))
                    raise RuntimeError(f"UniProxy error: {err}")

            streamctrl = msg.get("streamcontrol")
            if streamctrl and streamctrl.get("action") == 0 and (got_response or has_speak):
                break

        if voice_session and answer_text and self.voice not in ("shitova.gpu", "shitova"):
            return answer_text, self._tts_once(answer_text)
        return answer_text, b"".join(audio_chunks)

    def query(self, text: str, voice_session: bool = True, max_retries: int = 2) -> tuple[str, bytes]:
        if self.pro:
            return self._run_with_reconnect(
                lambda: self._query_pro_once(text, voice_session=voice_session),
                max_retries=max_retries,
            )
        return self._run_with_reconnect(
            lambda: self._query_once(text, voice_session=voice_session),
            max_retries=max_retries,
        )

    def tts(self, text: str, max_retries: int = 2) -> bytes:
        return self._run_with_reconnect(
            lambda: self._tts_once(text),
            max_retries=max_retries,
        )


def play_audio(audio_path: Path) -> None:
    ffplay = shutil.which("ffplay")
    if ffplay:
        subprocess.run(
            [ffplay, "-nodisp", "-autoexit", "-loglevel", "quiet", str(audio_path)],
            check=False,
        )
        return
    mpv = shutil.which("mpv")
    if mpv:
        subprocess.run([mpv, "--no-video", "--really-quiet", str(audio_path)], check=False)
        return
    if sys.platform == "win32":
        os.startfile(str(audio_path))  # type: ignore[attr-defined]


def handle_turn(
    client: AliceClient,
    prompt: str,
    out_path: Path,
    voice_session: bool,
    play: bool,
    tts_only: bool = False,
) -> None:
    if tts_only:
        audio = client.tts(prompt)
        if audio:
            out_path.write_bytes(audio)
            print(f"[TTS сохранен: {out_path} ({len(audio)} байт)]")
            if play:
                play_audio(out_path)
        else:
            print("[TTS: пустой ответ]")
        return

    text, audio = client.query(prompt, voice_session=voice_session)
    print(f"\nАлиса: {text or '(пустой ответ)'}")
    if voice_session and audio:
        out_path.write_bytes(audio)
        print(f"[аудио сохранено: {out_path} ({len(audio)} байт)]")
        if play:
            play_audio(out_path)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Консольный клиент для запросов к Алисе (UniProxy) и озвучки (TTS)."
    )
    parser.add_argument("prompt", nargs="?", help="Текст запроса или фраза для --tts (если не задан — интерактивный режим)")
    parser.add_argument("-c", "--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Путь к alice_config.json")
    parser.add_argument("-o", "--output", type=Path, default=Path("alice_reply.ogg"), help="Куда сохранять .ogg")
    parser.add_argument("--voice", default="shitova.gpu", help="Голос TTS (по умолчанию shitova.gpu)")
    parser.add_argument("--pro", action="store_true", help="Режим Алиса Про / YandexGPT через протокол b'AAPI' (по умолчанию классический режим 2017)")
    parser.add_argument("--tts", action="store_true", help="Режим прямого синтеза речи (озвучить введённый текст)")
    parser.add_argument("--no-audio", action="store_true", help="Только текст, без скачивания озвучки")
    parser.add_argument("--play", action="store_true", help="Автоматически воспроизводить ответ (ffplay/mpv)")
    args = parser.parse_args()

    cfg = load_config(args.config)
    client = AliceClient(cfg, voice=args.voice, pro=args.pro)
    client.connect()
    try:
        if args.prompt:
            handle_turn(client, args.prompt, args.output, not args.no_audio, args.play, tts_only=args.tts)
            return 0

        mode = "TTS-режим" if args.tts else ("Режим Алиса Про (YandexGPT)" if args.pro else "Интерактивный режим (2017)")
        print(f"{mode} (Ctrl+C или пустая строка для выхода).")
        idx = 1
        while True:
            try:
                prompt = input("\nТекст: " if args.tts else "\nТы: ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not prompt:
                break
            out_file = args.output if args.output != Path("alice_reply.ogg") else Path(f"alice_reply_{idx}.ogg")
            handle_turn(client, prompt, out_file, not args.no_audio, args.play, tts_only=args.tts)
            idx += 1
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
