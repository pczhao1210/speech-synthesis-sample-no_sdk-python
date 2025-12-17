import argparse
import json
import ssl
import time
import threading
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple

import websocket
import yaml
from loguru import logger

# Simple WS speech-to-text client (conversation mode) that transcodes input to WAV for STT.
# Reads config.yaml for region/key/language, sends one file, saves transcript to out.txt.


def load_config(path: Path) -> Dict:
    if not path.exists():
        logger.error("Config file not found: {}", path)
        sys.exit(1)
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def build_auth_headers(cfg: Dict) -> Tuple[Dict[str, str], Optional[str]]:
    headers = {"User-Agent": "custom-ws-asr", "Origin": "https://speech.platform.bing.com"}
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


def build_ws_url(cfg: Dict, connection_id: str) -> str:
    region = cfg.get("region", "eastus2")
    lang = cfg.get("recognition_language") or cfg.get("output_language") or cfg.get("input_language") or "en-US"
    endpoint = cfg.get("stt_endpoint_override") or "wss://{region}.stt.speech.microsoft.com/speech/recognition/conversation/cognitiveservices/v1".format(
        region=region
    )
    sep = "&" if "?" in endpoint else "?"
    return f"{endpoint}{sep}language={lang}&X-ConnectionId={connection_id}"


def split_headers_body(payload: str):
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


class WsAsrClient:
    def __init__(self, cfg: Dict, audio_path: Path, out_path: Path, debug: bool = False):
        self.cfg = cfg
        self.audio_path = audio_path
        self.out_path = out_path
        self.req_id = uuid.uuid4().hex
        self.conn_id = uuid.uuid4().hex
        self.headers, _ = build_auth_headers(cfg)
        self.ws_url = build_ws_url(cfg, self.conn_id)
        self.transcript_parts = []
        self.debug = debug
        self.final_received = False
        self.end_timer: Optional[threading.Timer] = None

    def _now_iso(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def _probe_audio(self, src: Path) -> Dict:
        """Use ffprobe to inspect container/codec for quick sanity checks."""
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=format_name,format_long_name",
            "-show_entries",
            "stream=index,codec_name,codec_type",
            "-of",
            "json",
            str(src),
        ]
        try:
            res = subprocess.run(cmd, check=True, capture_output=True)
            return json.loads(res.stdout or b"{}")
        except FileNotFoundError:
            logger.warning("ffprobe not found; skip preflight check")
            return {}
        except Exception as exc:  # noqa: BLE001
            logger.warning("ffprobe failed: {}", exc)
            return {}

    def _to_pcm16_mono(self, src: Path) -> bytes:
        """Transcode input to 16 kHz 16-bit mono PCM (raw) via ffmpeg."""
        probe = self._probe_audio(src)
        fmt_name = probe.get("format", {}).get("format_name") if probe else None
        streams = probe.get("streams", []) if probe else []
        audio_codecs = [s.get("codec_name") for s in streams if s.get("codec_type") == "audio"]
        if fmt_name and fmt_name.startswith("wav") and audio_codecs and audio_codecs[0] != "pcm_s16le":
            logger.warning("输入文件扩展名为 wav，但检测到音频编码为 {}，将自动转码", audio_codecs[0])
        elif fmt_name and not fmt_name.startswith("wav"):
            logger.info("检测到容器格式: {}，将转码为 16k PCM", fmt_name)

        cmd = [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(src),
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "s16le",
            "pipe:1",
        ]
        try:
            res = subprocess.run(cmd, check=True, capture_output=True)
            return res.stdout
        except FileNotFoundError:
            logger.error("ffmpeg not found; install ffmpeg or provide WAV/PCM input")
            sys.exit(1)
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr.decode(errors="ignore") if exc.stderr else ""
            logger.error("ffmpeg failed: {}", stderr.strip())
            sys.exit(1)

    def _send_speech_config(self, ws):
        # Minimal config for conversation mode
        body = json.dumps(
            {
                "context": {
                    "system": {"name": "custom-ws-asr", "version": "1.0"},
                    "audio": {"format": "audio-16khz-16bit-mono-pcm"},
                }
            }
        )
        msg = (
            f"Path: speech.config\r\n"
            f"X-RequestId: {self.req_id}\r\n"
            f"X-Timestamp: {self._now_iso()}\r\n"
            f"Content-Type: application/json\r\n\r\n"
            f"{body}"
        )
        ws.send(msg)

    def _send_audio(self, ws):
        pcm_bytes = self._to_pcm16_mono(self.audio_path)
        chunk = 3200  # ~100ms @16kHz 16-bit mono (2 bytes per sample)
        for offset in range(0, len(pcm_bytes), chunk):
            payload = pcm_bytes[offset : offset + chunk]
            header = (
                f"Path: audio\r\n"
                f"X-RequestId: {self.req_id}\r\n"
                f"X-Timestamp: {self._now_iso()}\r\n"
                f"Content-Type: audio/pcm\r\n\r\n"
            ).encode("utf-8")
            frame = len(header).to_bytes(2, "big") + header + payload
            ws.send(frame, opcode=websocket.ABNF.OPCODE_BINARY)
            if self.debug:
                logger.debug("Sent audio chunk offset={} size={}", offset, len(payload))
            time.sleep(0.02)  # pacing to avoid overruns

        # Send audio.end marker (text frame)
        end_hdr = (
            f"Path: audio.end\r\n"
            f"X-RequestId: {self.req_id}\r\n"
            f"X-Timestamp: {self._now_iso()}\r\n\r\n"
        )
        ws.send(end_hdr)
        if self.debug:
            logger.debug("Sent audio.end")

        # Guard: if服务端未返回 phrase/turn.end，在一定时间后主动关闭，避免挂起
        def _guard_close():
            if not self.final_received:
                logger.warning("超时未收到 speech.phrase，主动关闭连接")
                ws.close()

        self.end_timer = threading.Timer(8.0, _guard_close)
        self.end_timer.start()

    def _on_open(self, ws):
        logger.info("WebSocket opened; sending speech.config and audio")
        self._send_speech_config(ws)
        self._send_audio(ws)

    def _on_message(self, _ws, message):
        headers, body = split_headers_body(message)
        path = headers.get("Path", "")
        if self.debug:
            logger.debug("Text frame path={} headers={} body={}", path, headers, body)
        if path == "speech.hypothesis":
            # Interim
            hyp = body.replace("\n", " ").strip()
            if hyp:
                logger.info("Hypothesis: {}", hyp)
        elif path == "speech.phrase":
            # Final result JSON
            self.transcript_parts.append(body)
            logger.info("Final phrase received")
            self.final_received = True
            _ws.close()
        elif path == "turn.end":
            logger.info("Recognition completed")
            _ws.close()

    def _on_data(self, ws, message, data_type, _cont):
        # websocket-client already calls on_message for text frames; avoid double-processing.
        if data_type == websocket.ABNF.OPCODE_TEXT:
            return

        # Some servers may send text inside binary frames; attempt decode.
        if data_type == websocket.ABNF.OPCODE_BINARY:
            try:
                decoded = message.decode("utf-8") if isinstance(message, (bytes, bytearray)) else str(message)
                self._on_message(ws, decoded)
            except Exception:  # noqa: BLE001
                if self.debug:
                    logger.debug("Binary frame not UTF-8; len {}", len(message) if message else 0)
        elif self.debug:
            logger.debug("Unhandled data_type {} len {}", data_type, len(message) if message else 0)

    def _on_error(self, _ws, error):
        logger.error("WebSocket error: {}", error)

    def _on_close(self, _ws, status_code, msg):
        logger.info("WebSocket closed: code={} msg={}", status_code, msg)

    def start(self):
        if self.debug:
            websocket.enableTrace(True)
        ws = websocket.WebSocketApp(
            self.ws_url,
            header=[f"{k}: {v}" for k, v in self.headers.items()],
            on_open=self._on_open,
            on_message=self._on_message,
            on_data=self._on_data,
            on_error=self._on_error,
            on_close=self._on_close,
        )
        sslopt = {"cert_reqs": ssl.CERT_NONE}
        logger.info("Connecting to {}", self.ws_url)
        ws.run_forever(sslopt=sslopt, ping_interval=15, ping_timeout=10)

        # Save transcript
        if self.transcript_parts:
            out_texts = []
            for part in self.transcript_parts:
                out_texts.append(part)
            self.out_path.write_text("\n".join(out_texts), encoding="utf-8")
            logger.info("Transcript saved to {}", self.out_path)
        else:
            logger.warning("No transcript received; out.txt not written")


def parse_args():
    ap = argparse.ArgumentParser(description="Azure Speech WS ASR (transcodes input to 16k WAV)")
    ap.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    ap.add_argument("--audio", default="out.mp3", help="Input audio; will be transcoded to 16k PCM WAV")
    ap.add_argument("--out", default="out.txt", help="Output transcript path")
    ap.add_argument("--debug", action="store_true", help="Enable websocket trace")
    return ap.parse_args()


def main():
    args = parse_args()
    cfg = load_config(Path(args.config))
    audio_path = Path(args.audio)
    out_path = Path(args.out)

    if not audio_path.exists():
        logger.error("Audio file not found: {}", audio_path)
        sys.exit(1)

    client = WsAsrClient(cfg=cfg, audio_path=audio_path, out_path=out_path, debug=args.debug)
    client.start()


if __name__ == "__main__":
    main()
