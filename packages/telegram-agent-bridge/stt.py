#!/usr/bin/env python3
"""Optional local voice transcription helper powered by faster-whisper."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys

INSTALL_CMD = 'python3 -m pip install --user "faster-whisper>=1.0.0"'


def missing_whisper_hint(lang: str = "en") -> str:
    if lang == "ru":
        return (
            "Пакет распознавания голоса faster-whisper не установлен. "
            f"Установите его командой: {INSTALL_CMD}"
        )
    return (
        "Optional voice transcription package faster-whisper is not installed. "
        f"Install it with: {INSTALL_CMD}"
    )


def is_faster_whisper_available() -> bool:
    return importlib.util.find_spec("faster_whisper") is not None


def transcribe_audio_files(
    audio_paths: list[str],
    lang: str = "en",
    model_name: str | None = None,
    force_missing_for_test: bool = False,
) -> tuple[str, str]:
    if not audio_paths:
        return "", ""
    if force_missing_for_test or not is_faster_whisper_available():
        return "", missing_whisper_hint(lang)

    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return "", missing_whisper_hint(lang)

    chosen_model = (model_name or os.environ.get("STT_WHISPER_MODEL", "small")).strip() or "small"
    device = (os.environ.get("STT_WHISPER_DEVICE", "cpu")).strip() or "cpu"
    compute_type = (os.environ.get("STT_WHISPER_COMPUTE_TYPE", "int8")).strip() or "int8"

    try:
        model = WhisperModel(chosen_model, device=device, compute_type=compute_type)
        transcripts: list[str] = []
        for audio_path in audio_paths:
            segments, _info = model.transcribe(audio_path, beam_size=3)
            joined = " ".join(seg.text.strip() for seg in segments if seg.text and seg.text.strip()).strip()
            if joined:
                transcripts.append(joined)
        full_text = " ".join(transcripts).strip()
        if not full_text:
            err = "Пустая расшифровка голосового сообщения" if lang == "ru" else "Voice message produced an empty transcript"
            return "", err
        return full_text, ""
    except Exception as exc:
        return "", str(exc)[:300]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="telegram-bridge-stt")
    parser.add_argument("--lang", default="en", choices=["en", "ru"])
    parser.add_argument("--model", default="")
    parser.add_argument("files", nargs="+")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    text, err = transcribe_audio_files(args.files, lang=args.lang, model_name=args.model or None)
    print(json.dumps({"text": text, "error": err}, ensure_ascii=False))
    return 0 if text and not err else 1


if __name__ == "__main__":
    raise SystemExit(main())
