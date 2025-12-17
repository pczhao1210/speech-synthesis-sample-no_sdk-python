import argparse
import json
import ssl
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple

import websocket
import yaml
from loguru import logger


def load_config(path: Path) -> Dict:
    if not path.exists():
        logger.error("Config file not found: {}", path)
        sys.exit(1)
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def passthrough_output_format(val: str) -> str:
    """不做规范化，原样透传（空则使用默认 mp3）。"""
    return val or "audio-24khz-48kbitrate-mono-mp3"


def build_auth_headers(cfg: Dict) -> Tuple[Dict[str, str], Optional[str]]:
    headers = {"User-Agent": "custom-ws-tts", "Origin": "https://speech.platform.bing.com"}
    token_used = None
    if cfg.get("auth_token"):
        token_used = cfg["auth_token"].strip()
        headers["Authorization"] = f"Bearer {token_used}"
    elif cfg.get("subscription_key"):
        headers["Ocp-Apim-Subscription-Key"] = cfg["subscription_key"].strip()
    else:
        logger.error("No auth_token or subscription_key provided in config.")
        sys.exit(1)
    return headers, token_used


def synth_config_body(cfg: Dict) -> str:
    output_format = passthrough_output_format(cfg.get("output_format", "audio-24khz-48kbitrate-mono-mp3"))
    metadata = {
        "sentenceBoundaryEnabled": False,
        "wordBoundaryEnabled": bool(cfg.get("callbacks", {}).get("wordBoundary", False)),
    }
    body = {
        "context": {
            "system": {"name": "custom-ws-client", "version": "1.0"},
            "os": {"platform": sys.platform},
        },
        "synthesis": {
            "audio": {
                "metadataoptions": metadata,
                "outputFormat": output_format,
            }
        },
    }
    return json.dumps(body)


def build_ssml(cfg: Dict, text: str) -> str:
    voice = cfg.get("voice", "ja-JP-NanamiNeural")
    lang = cfg.get("output_language", cfg.get("input_language", "ja-JP"))
    return (
        f"<speak version=\"1.0\" xml:lang=\"{lang}\" "
        f"xmlns=\"http://www.w3.org/2001/10/synthesis\">"
        f"<voice name=\"{voice}\">{text}</voice>"
        "</speak>"
    )


def build_ws_url(cfg: Dict, connection_id: str) -> str:
    endpoint = cfg.get("endpoint_override") or "wss://{region}.tts.speech.microsoft.com/cognitiveservices/websocket/v1".format(
        region=cfg.get("region", "japaneast")
    )
    sep = "&" if "?" in endpoint else "?"
    return f"{endpoint}{sep}X-ConnectionId={connection_id}"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def split_headers_body(payload: str) -> Tuple[Dict[str, str], str]:
    # Text frames are also header + CRLF CRLF + body
    parts = payload.split("\r\n\r\n", 1)
    header_part = parts[0]
    body = parts[1] if len(parts) > 1 else ""
    headers = {}
    for line in header_part.split("\r\n"):
        if not line or ":" not in line:
            continue
        key, val = line.split(":", 1)
        headers[key.strip()] = val.strip()
    return headers, body


def parse_binary_message(message: bytes) -> Tuple[Dict[str, str], bytes]:
    # Some frames arrive with leading null/0x80 bytes and without a blank line
    # between headers and payload; be more forgiving when extracting audio.
    msg = message.lstrip(b"\x00\x80")

    splitter = b"\r\n\r\n"
    if splitter in msg:
        header_raw, audio = msg.split(splitter, 1)
        headers, _ = split_headers_body(header_raw.decode("utf-8", errors="ignore"))
        return headers, audio

    # Fallback: sometimes the service omits the double CRLF; use Path marker.
    marker = msg.rfind(b"\r\nPath:audio\r\n")
    if marker != -1:
        header_raw = msg[: marker + len(b"\r\nPath:audio\r\n")]
        headers, _ = split_headers_body(header_raw.decode("utf-8", errors="ignore"))
        audio = msg[marker + len(b"\r\nPath:audio\r\n") :]
        return headers, audio

    # Last resort: hunt for common audio signatures and split there.
    for sig in (b"RIFF", b"ID3", b"\xFF\xF3", b"\xFF\xFB"):
        idx = msg.find(sig)
        if idx > 0:
            header_raw = msg[:idx]
            headers, _ = split_headers_body(header_raw.decode("utf-8", errors="ignore"))
            return headers, msg[idx:]

    return {}, msg


def sniff_audio_format(audio: bytes) -> Optional[str]:
    if not audio:
        return None
    if audio.startswith(b"RIFF"):
        return "wav"
    if audio.startswith(b"ID3") or audio[:2] == b"\xFF\xFB":
        return "mp3"
    return None


def ext_for_format(fmt: str) -> str:
    if fmt == "mp3":
        return "mp3"
    if fmt in {"wav", "pcm"}:
        return "wav"
    return fmt


def start_ffplay(output_format: str) -> subprocess.Popen:
    # 如果是 mp3 则显式指定 -f mp3，否则让 ffplay 根据头部自动识别（riff/wav）。
    cmd = ["ffplay", "-loglevel", "warning", "-autoexit", "-nodisp"]
    if "mp3" in output_format.lower():
        cmd += ["-f", "mp3"]
    cmd += ["-i", "-"]
    try:
        return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=None)
    except FileNotFoundError:
        logger.error("ffplay not found. Install ffmpeg or run with --no-play to save only.")
        sys.exit(1)


class TtsClient:
    """封装核心步骤：构造请求、连 WS、收流、播放、存储。"""

    def __init__(self, cfg: Dict, text: str, save_path: Optional[Path], no_play: bool, show_events: bool, debug: bool):
        self.cfg = cfg
        self.text = text
        self.save_path = save_path
        self.no_play = no_play
        self.show_events = show_events
        self.debug = debug
        self.req_id = uuid.uuid4().hex
        self.conn_id = uuid.uuid4().hex
        self.headers, _ = build_auth_headers(cfg)
        self.ws_url = build_ws_url(cfg, self.conn_id)
        self.output_format = passthrough_output_format(cfg.get("output_format", "riff-24khz-16bit-mono-pcm"))
        ws_subproto = cfg.get("ws_subprotocol")
        self.subprotocols = [ws_subproto] if ws_subproto else None
        self.ffplay_proc: Optional[subprocess.Popen] = None
        self.audio_file = None
        self.actual_content_type: Optional[str] = None
        self.sniffed_format: Optional[str] = None

    def _send_speech_config(self, ws):
        speech_cfg = synth_config_body(self.cfg)
        speech_msg = (
            f"Path: speech.config\r\n"
            f"X-RequestId: {self.req_id}\r\n"
            f"X-Timestamp: {now_iso()}\r\n"
            f"X-Microsoft-OutputFormat: {self.output_format}\r\n"
            f"Content-Type: application/json\r\n\r\n"
            f"{speech_cfg}"
        )
        ws.send(speech_msg)

    def _send_ssml(self, ws):
        ssml = build_ssml(self.cfg, self.text)
        ssml_msg = (
            f"Path: ssml\r\n"
            f"X-RequestId: {self.req_id}\r\n"
            f"X-Timestamp: {now_iso()}\r\n"
            f"X-Microsoft-OutputFormat: {self.output_format}\r\n"
            f"Content-Type: application/ssml+xml\r\n\r\n"
            f"{ssml}"
        )
        ws.send(ssml_msg)

    def _on_open(self, ws):
        logger.info("WebSocket opened; sending speech.config and ssml")
        self._send_speech_config(ws)
        self._send_ssml(ws)

    def _handle_audio(self, audio: bytes):
        logger.debug("Audio chunk received: {} bytes", len(audio))
        if self.sniffed_format is None:
            sniff = sniff_audio_format(audio)
            if sniff:
                self.sniffed_format = sniff
                logger.info("Sniffed audio format: {} (first bytes: {})", sniff, audio[:8].hex())
                if self.save_path:
                    expected_ext = self.save_path.suffix.lower().lstrip(".")
                    target_ext = ext_for_format(sniff)
                    if expected_ext and expected_ext != target_ext:
                        logger.warning("Saved extension .{} may not match actual format {}; consider using .{}", expected_ext, sniff, target_ext)
        # Lazy-start ffplay based on detected content type or sniff result
        if not self.no_play and self.ffplay_proc is None:
            play_fmt = self.output_format
            if self.actual_content_type and "mpeg" in self.actual_content_type.lower():
                play_fmt = "mp3"
            elif self.sniffed_format == "mp3":
                play_fmt = "mp3"
            elif self.sniffed_format == "wav":
                play_fmt = "wav"
            self.ffplay_proc = start_ffplay(play_fmt)
            logger.info("ffplay started for streaming playback (format={})", play_fmt)
        if self.ffplay_proc and self.ffplay_proc.stdin:
            try:
                self.ffplay_proc.stdin.write(audio)
                self.ffplay_proc.stdin.flush()
            except BrokenPipeError:
                logger.warning("ffplay pipe broken; stopping playback")
                self.ffplay_proc = None
        if self.audio_file:
            self.audio_file.write(audio)

    def _on_message(self, ws, message):
        # Binary frames are handled only via _on_data to avoid double-processing.
        if isinstance(message, bytes):
            return

        headers_t, body = split_headers_body(message)
        path = headers_t.get("Path", "")
        if self.debug:
            logger.debug("Text frame Path={} headers={} body={} ", path, headers_t, body)
        if path == "turn.start":
            logger.info("Synthesis started (request_id={})", self.req_id)
        elif path == "turn.end":
            logger.info("Synthesis completed (request_id={})", self.req_id)
            if self.ffplay_proc and self.ffplay_proc.stdin:
                try:
                    self.ffplay_proc.stdin.close()
                except Exception:
                    pass
            ws.close()
        elif path == "response":
            if body and self.debug:
                logger.debug("Response body: {}", body)
        elif path == "audio":
            # text audio path without payload: ignore
            return
        else:
            if self.show_events or self.debug:
                logger.info("Event {} headers {} body {}", path, headers_t, body)

    def _on_data(self, ws, message, data_type, _cont):
        # Ensure binary frames are handled even if websocket-client routes via on_data
        if data_type == websocket.ABNF.OPCODE_BINARY:
            headers_b, audio = parse_binary_message(message)
            if headers_b:
                if self.debug:
                    logger.debug("Binary(headers via on_data): {}", headers_b)
                ct = headers_b.get("Content-Type")
                if ct:
                    logger.info("Audio Content-Type: {}", ct)
                    if self.actual_content_type is None:
                        self.actual_content_type = ct
            if audio:
                self._handle_audio(audio)
        elif data_type == websocket.ABNF.OPCODE_TEXT:
            if isinstance(message, str):
                self._on_message(ws, message)
            else:
                self._on_message(ws, message.decode("utf-8", errors="ignore"))
        else:
            if self.debug:
                logger.debug("Unhandled data_type {}", data_type)

    def _on_error(self, _ws, error):
        logger.error("WebSocket error: {}", error)

    def _on_close(self, _ws, status_code, msg):
        logger.info("WebSocket closed: code={} msg={}", status_code, msg)
        if self.ffplay_proc and self.ffplay_proc.stdin:
            self.ffplay_proc.stdin.close()
        if self.ffplay_proc:
            try:
                self.ffplay_proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                logger.warning("ffplay still running; terminating")
                self.ffplay_proc.terminate()
                try:
                    self.ffplay_proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self.ffplay_proc.kill()
            rc = self.ffplay_proc.returncode
            if rc not in (0, None):
                logger.warning("ffplay exited with code {}", rc)
        if self.audio_file:
            self.audio_file.close()

    def start(self):
        if self.save_path:
            self.audio_file = self.save_path.open("wb")
            logger.info("Saving audio to {}", self.save_path)

        if self.debug:
            websocket.enableTrace(True)

        ws_kwargs = {
            "header": [f"{k}: {v}" for k, v in self.headers.items()],
            "on_open": self._on_open,
            "on_message": self._on_message,
            "on_data": self._on_data,
            "on_error": self._on_error,
            "on_close": self._on_close,
        }
        if self.subprotocols:
            ws_kwargs["subprotocols"] = self.subprotocols

        ws = websocket.WebSocketApp(self.ws_url, **ws_kwargs)

        sslopt = {"cert_reqs": ssl.CERT_NONE}
        logger.info("Connecting to {}", self.ws_url)
        ws.run_forever(sslopt=sslopt, ping_interval=15, ping_timeout=10)


def parse_args():
    parser = argparse.ArgumentParser(description="Azure Speech WS TTS (no SDK)")
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    parser.add_argument("--text", help="Text to synthesize; if omitted, will prompt")
    parser.add_argument("--save", dest="save", help="Save audio to this path (mp3)")
    parser.add_argument("--no-play", action="store_true", help="Do not play, only optional save")
    parser.add_argument("--show-events", action="store_true", help="Print optional events (wordBoundary/bookmark/viseme)")
    parser.add_argument("--debug", action="store_true", help="Verbose debug logs")
    return parser.parse_args()


def main():
    args = parse_args()
    cfg_path = Path(args.config)
    cfg = load_config(cfg_path)

    text = args.text or input("输入要合成的文本: ").strip()
    if not text:
        logger.error("No text provided.")
        sys.exit(1)

    if args.debug:
        logger.remove()
        logger.add(sys.stderr, level="DEBUG")

    save_path = Path(args.save) if args.save else None

    client = TtsClient(
        cfg=cfg,
        text=text,
        save_path=save_path,
        no_play=args.no_play,
        show_events=args.show_events,
        debug=args.debug,
    )
    client.start()


if __name__ == "__main__":
    main()
