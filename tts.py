"""
tts.py
  - Text-to-speech wrappers for OpenAI and ElevenLabs.
  - Returns a local .mp3 file path that Twilio can serve.
  - Files are written to a temp directory and cleaned up after the call.
  
"""

import os
import uuid
import logging
from pathlib import Path

import httpx
from openai import OpenAI

logger = logging.getLogger(__name__)

# Temp audio dir — served by FastAPI as static files so Twilio can fetch them
AUDIO_DIR = Path("audio_cache")
AUDIO_DIR.mkdir(exist_ok=True)


def _audio_path() -> Path:
    return AUDIO_DIR / f"{uuid.uuid4().hex}.mp3"


def synthesize_openai(text: str, voice: str = "nova") -> Path:
    """
    Synthesize speech via OpenAI TTS. Returns path to .mp3 file.
    Voices: alloy, echo, fable, onyx, nova, shimmer
    """
    client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    out = _audio_path()

    response = client.audio.speech.create(
        model="tts-1",       # tts-1-hd is higher quality but slower; tts-1 is fine for calls
        voice=voice,
        input=text,
        response_format="mp3",
    )
    response.stream_to_file(str(out))
    logger.debug(f"OpenAI TTS → {out} ({len(text)} chars)")
    return out


def synthesize_elevenlabs(text: str, voice_id: str | None = None) -> Path:
    """
    Synthesize speech via ElevenLabs. Returns path to .mp3 file.
    Falls back to a default voice if voice_id is None.

    ElevenLabs free tier voices that work well:
    - "pNInz6obpgDQGcFmaJgB" — Adam (adult male, neutral)
    - "EXAVITQu4vr4xnSDxMaL" — Bella (adult female, warm)
    - "jBpfuIE2acCO8z3wKNLl" — Gigi (child-adjacent, lighter)
    """
    api_key = os.environ["ELEVENLABS_API_KEY"]

    # Default voice mapping by scenario intent (can be overridden)
    if voice_id is None:
        voice_id = os.environ.get("ELEVENLABS_VOICE_ID_ADULT", "EXAVITQu4vr4xnSDxMaL")

    out = _audio_path()
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"

    payload = {
        "text": text,
        "model_id": "eleven_turbo_v2",   # lowest latency model
        "voice_settings": {
            "stability": 0.4,            # lower = more expressive/varied
            "similarity_boost": 0.75,
            "style": 0.0,
            "use_speaker_boost": True,
        },
    }

    with httpx.Client(timeout=30) as client:
        resp = client.post(
            url,
            json=payload,
            headers={
                "xi-api-key": api_key,
                "Content-Type": "application/json",
                "Accept": "audio/mpeg",
            },
        )
        resp.raise_for_status()
        out.write_bytes(resp.content)

    logger.debug(f"ElevenLabs TTS → {out} ({len(text)} chars)")
    return out


def synthesize(text: str, provider: str, voice: str | None = None) -> Path:
    """
    Unified TTS entry point. provider is "openai" or "elevenlabs".
    Returns path to generated .mp3 file.
    """
    text = text.strip()
    if not text:
        raise ValueError("Cannot synthesize empty text")

    if provider == "openai":
        return synthesize_openai(text, voice=voice or "nova")
    elif provider == "elevenlabs":
        return synthesize_elevenlabs(text, voice_id=voice)
    else:
        raise ValueError(f"Unknown TTS provider: {provider}")


def cleanup_audio(path: Path) -> None:
    """Delete a temp audio file after Twilio has fetched it."""
    try:
        path.unlink(missing_ok=True)
    except Exception as e:
        logger.warning(f"Failed to delete audio file {path}: {e}")
