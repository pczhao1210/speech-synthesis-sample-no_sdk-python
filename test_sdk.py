import azure.cognitiveservices.speech as speechsdk
from pathlib import Path
import yaml

TEXT = "こんにちは"
OUT = Path("sdk_out.wav")
RAW_OUT = Path("sdk_raw.bin")


def sniff_fmt(buf: bytes) -> str:
    if buf.startswith(b"RIFF"):
        return "wav/riff"
    if buf.startswith(b"ID3") or buf[:2] in (b"\xFF\xFB", b"\xFF\xF3", b"\xFF\xF2"):
        return "mp3/mpeg"
    if buf.startswith(b"OggS"):
        return "ogg/opus?"
    return "unknown"


def main():
    import os

    cfg_path = Path("config.yaml")
    if not cfg_path.exists():
        raise SystemExit("config.yaml not found")
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}

    key = cfg.get("subscription_key") or cfg.get("auth_token")
    region = cfg.get("region", "eastus2")
    fmt_env = cfg.get("output_format", "riff-24khz-16bit-mono-pcm")
    if not key:
        raise SystemExit("subscription_key/auth_token missing in config.yaml")

    speech_config = speechsdk.SpeechConfig(subscription=key, region=region)
    if cfg.get("voice"):
        speech_config.speech_synthesis_voice_name = cfg.get("voice")
    if cfg.get("output_language"):
        speech_config.speech_synthesis_language = cfg.get("output_language")
    # Map config value (rest-style) to SDK enum name by normalizing
    # Example: riff-24khz-16bit-mono-pcm -> Riff24Khz16BitMonoPcm
    # Map REST-style format to SDK enum name. Prefer explicit map; otherwise heuristic.
    explicit_map = {
        "raw-48khz-16bit-mono-pcm": "Raw48Khz16BitMonoPcm",
        "raw-24khz-16bit-mono-pcm": "Raw24Khz16BitMonoPcm",
        "raw-16khz-16bit-mono-pcm": "Raw16Khz16BitMonoPcm",
        "riff-48khz-16bit-mono-pcm": "Riff48Khz16BitMonoPcm",
        "riff-24khz-16bit-mono-pcm": "Riff24Khz16BitMonoPcm",
        "riff-16khz-16bit-mono-pcm": "Riff16Khz16BitMonoPcm",
        "audio-48khz-96kbitrate-mono-mp3": "Audio48Khz96KBitRateMonoMp3",
        "audio-24khz-48kbitrate-mono-mp3": "Audio24Khz48KBitRateMonoMp3",
        "audio-24khz-96kbitrate-mono-mp3": "Audio24Khz96KBitRateMonoMp3",
    }

    def cfg_to_enum_name(val: str) -> str:
        if val in explicit_map:
            return explicit_map[val]
        parts = val.replace("-", " ").split()
        normalized = []
        for p in parts:
            if p.endswith("khz"):
                head = p[:-3]
                normalized.append(head + "Khz")
            elif p.endswith("kbitrate"):
                head = p[:-8]
                normalized.append(head + "KBitRate")
            else:
                normalized.append(p.capitalize())
        return "".join(normalized)

    enum_name = cfg_to_enum_name(fmt_env)
    if not hasattr(speechsdk.SpeechSynthesisOutputFormat, enum_name):
        # Fallback: try uppercase with underscores
        enum_name = fmt_env.replace("-", "_").upper()
    fmt = getattr(speechsdk.SpeechSynthesisOutputFormat, enum_name, None)
    if fmt is None:
        raise SystemExit(f"Invalid output_format in config.yaml: {fmt_env} -> {enum_name}")

    # If requesting raw PCM but writing to WAV file, prefer riff container to avoid invalid headers
    if fmt_env.startswith("raw-"):
        fmt = speechsdk.SpeechSynthesisOutputFormat.Riff24Khz16BitMonoPcm
        print("Note: raw-* requested; using Riff24Khz16BitMonoPcm for valid WAV output")
    speech_config.set_speech_synthesis_output_format(fmt)

    audio_config = speechsdk.audio.AudioOutputConfig(filename=str(OUT))
    synthesizer = speechsdk.SpeechSynthesizer(speech_config=speech_config, audio_config=audio_config)
    result = synthesizer.speak_text(TEXT)

    if result.reason != speechsdk.ResultReason.SynthesizingAudioCompleted:
        print("Synthesis failed:", result.reason)
        try:
            print("Cancellation:", result.cancellation_details)
        except Exception:
            pass
        return

    stream = speechsdk.AudioDataStream(result)
    print("Available bytes:", stream.available_size)

    # Dump the raw SDK return as-is (container already chosen by set_speech_synthesis_output_format)
    raw_bytes = bytes(result.audio_data)
    RAW_OUT.write_bytes(raw_bytes)
    preview = raw_bytes[:32]
    print(f"Raw dump saved to {RAW_OUT} ({len(raw_bytes)} bytes)")
    print("Header preview (hex):", preview.hex())
    print("Sniffed format:", sniff_fmt(raw_bytes))

    # The configured AudioOutputConfig already wrote decoded audio to OUT
    print(f"Saved to {OUT}")

    # Optional: inspect with ffprobe if available
    import subprocess
    try:
        probe = subprocess.run(
            ["ffprobe", "-hide_banner", str(OUT)],
            capture_output=True,
            text=True,
            check=False,
        )
        print(probe.stderr or probe.stdout)
    except FileNotFoundError:
        print("ffprobe not installed; skipped format inspection")


if __name__ == "__main__":
    main()
