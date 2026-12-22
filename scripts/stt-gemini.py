#!/usr/bin/env python3
"""Gemini STT command provider for Hermes (stt.providers.gemini type: command).

Usage: stt-gemini.py <audio_path> [model]
Reads GEMINI_API_KEY through Hermes's provider-secret resolver, or directly from the environment for standalone use. Prints the transcript to stdout
(Hermes uses stdout when no {output_path} file is written).
"""
import base64
import json
import mimetypes
import os
import sys
import urllib.request

MIME_BY_EXT = {
    ".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/ogg",
    ".mp3": "audio/mp3", ".wav": "audio/wav", ".m4a": "audio/mp4",
    ".mp4": "audio/mp4", ".aac": "audio/aac", ".flac": "audio/flac",
    ".webm": "audio/webm", ".aiff": "audio/aiff", ".aif": "audio/aiff",
}
DEFAULT_MODEL = "gemini-3.5-transcribe"
PROMPT = (
    "Transcribe this audio verbatim. Preserve names, numbers, technical terms and "
    "mixed-language speech exactly as spoken. Output only the transcript, with no "
    "commentary, labels or formatting."
)


def _api_key():
    try:
        from tools.tool_backend_helpers import resolve_provider_secret
    except ModuleNotFoundError as exc:
        if exc.name in {"tools", "tools.tool_backend_helpers"}:
            return os.environ.get("GEMINI_API_KEY", "")
        raise
    return resolve_provider_secret("GEMINI_API_KEY", "gemini")


def _transcript(body):
    if not isinstance(body, dict):
        raise ValueError("response is not an object")
    candidates = body.get("candidates")
    if candidates is None:
        return ""
    if not isinstance(candidates, list):
        raise ValueError("candidates is not a list")
    if not candidates:
        return ""
    candidate = candidates[0]
    if not isinstance(candidate, dict):
        raise ValueError("candidate is not an object")
    content = candidate.get("content")
    if not isinstance(content, dict):
        raise ValueError("content is not an object")
    parts = content.get("parts")
    if not isinstance(parts, list):
        raise ValueError("parts is not a list")
    texts = []
    for part in parts:
        if not isinstance(part, dict):
            raise ValueError("part is not an object")
        text = part.get("text", "")
        if not isinstance(text, str):
            raise ValueError("part text is not a string")
        texts.append(text)
    return "".join(texts).strip()


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: stt-gemini.py <audio_path> [model]", file=sys.stderr)
        return 2
    path = sys.argv[1]
    model = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else DEFAULT_MODEL
    try:
        key = _api_key()
    except ImportError as exc:
        print(f"Gemini credential resolver error: {exc}", file=sys.stderr)
        return 1
    if not key:
        print("GEMINI_API_KEY is not set", file=sys.stderr)
        return 1
    ext = os.path.splitext(path)[1].lower()
    mime = MIME_BY_EXT.get(ext) or mimetypes.guess_type(path)[0] or "audio/ogg"
    with open(path, "rb") as f:
        audio_b64 = base64.b64encode(f.read()).decode("ascii")
    payload = {
        "contents": [{
            "role": "user",
            "parts": [
                {"inline_data": {"mime_type": mime, "data": audio_b64}},
                {"text": PROMPT},
            ],
        }],
        "generationConfig": {"temperature": 0},
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as exc:
        print(f"Gemini HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:500]}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError) as exc:
        print(f"Gemini request failed: {exc}", file=sys.stderr)
        return 1
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        print(f"Gemini returned invalid JSON: {exc}", file=sys.stderr)
        return 1
    try:
        text = _transcript(body)
    except ValueError as exc:
        print(f"Gemini returned malformed response: {exc}; {json.dumps(body)[:500]}", file=sys.stderr)
        return 1
    if not text:
        print(f"Gemini returned no transcript: {json.dumps(body)[:500]}", file=sys.stderr)
        return 1
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
