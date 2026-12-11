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


class AliceClient:
    """UniProxy client with automatic reconnect on dropped TLS/WebSocket connections."""

    def __init__(self, cfg: dict, voice: str) -> None:
        self.cfg = cfg
        self.voice = voice
        self.uuid = cfg.get("uuid") or uuid.uuid4().hex
        self.prev_req_id: str | None = None
        self.sequence_number: int = 1
        self.ws: RawWebSocket | None = None

    def connect(self) -> None:
        self.close()
        ws = RawWebSocket(DEFAULT_HOST, DEFAULT_PORT, DEFAULT_PATH, timeout=15.0)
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

    def query(self, text: str, voice_session: bool = True, max_retries: int = 2) -> tuple[str, bytes]:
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
    parser.add_argument("--tts", action="store_true", help="Режим прямого синтеза речи (озвучить введённый текст)")
    parser.add_argument("--no-audio", action="store_true", help="Только текст, без скачивания озвучки")
    parser.add_argument("--play", action="store_true", help="Автоматически воспроизводить ответ (ffplay/mpv)")
    args = parser.parse_args()

    cfg = load_config(args.config)
    client = AliceClient(cfg, voice=args.voice)
    client.connect()
    try:
        if args.prompt:
            handle_turn(client, args.prompt, args.output, not args.no_audio, args.play, tts_only=args.tts)
            return 0

        mode = "TTS-режим" if args.tts else "Интерактивный режим"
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
