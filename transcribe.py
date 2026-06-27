"""
transcribe.py 
  - STT wrappers.

Modes:
  1. Deepgram (real-time, streaming) - used during live calls for low-latency agent speech recognition
  2. Whisper (post-call) - used after the call to produce clean final transcripts from recordings

Architecture:
  - Twilio streams audio via <Stream> TwiML to our WebSocket endpoint.
  - We forward audio chunks to Deepgram's streaming API and get transcripts back.
  - When Deepgram signals is_final=True, we accumulate the transcript 
    in a debounce buffer and flush after 2 seconds of silence.
"""

import os
import logging
from pathlib import Path

from openai import OpenAI

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Deepgram streaming — used in server.py WebSocket handler
# ---------------------------------------------------------------------------

DEEPGRAM_WS_URL = "wss://api.deepgram.com/v1/listen"

DEEPGRAM_PARAMS = {
    "model": "nova-2",              # best accuracy/speed tradeoff
    "language": "en-US",
    "encoding": "mulaw",            # Twilio streams mulaw 8kHz
    "sample_rate": "8000",
    "channels": "1",
    "punctuate": "true",
    "interim_results": "true",      # get partial transcripts for responsiveness
    "endpointing": "500",           # ms of silence before end-of-utterance signal
    "utterance_end_ms": "1500",     # additional buffer
    "smart_format": "true",
}


def build_deepgram_ws_url() -> str:
    """Build the authenticated Deepgram WebSocket URL."""
    params = "&".join(f"{k}={v}" for k, v in DEEPGRAM_PARAMS.items())
    return f"{DEEPGRAM_WS_URL}?{params}"


def parse_deepgram_response(data: dict) -> tuple[str, bool]:
    try:
        channel = data.get("channel") or data.get("results", {}).get("channels", [{}])[0]
        if isinstance(channel, list):
            channel = channel[0]
        alts = channel.get("alternatives", [{}])
        transcript = alts[0].get("transcript", "").strip()
        is_final = data.get("is_final", False)
        speech_final = data.get("speech_final", False)
        # Accept either speech_final OR is_final alone
        is_complete = speech_final or is_final
        return transcript, is_complete
    except (KeyError, IndexError, AttributeError):
        return "", False

# ---------------------------------------------------------------------------
# Whisper post-call transcription
# ---------------------------------------------------------------------------

def transcribe_file(audio_path: Path) -> str:
    """
    Transcribe a local audio file using OpenAI Whisper.
    Used for post-call cleanup transcription of recordings.
    Returns the full transcript text.
    """
    client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])

    with open(audio_path, "rb") as f:
        result = client.audio.transcriptions.create(
            model="whisper-1",
            file=f,
            response_format="text",
            language="en",
        )

    logger.info(f"Whisper transcribed {audio_path.name}: {len(result)} chars")
    return result


def transcribe_file_with_timestamps(audio_path: Path) -> dict:
    """
    Transcribe with word-level timestamps (verbose_json format).
    Useful for aligning bug report timestamps to the recording.
    Returns the full Whisper response dict.
    """
    client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])

    with open(audio_path, "rb") as f:
        result = client.audio.transcriptions.create(
            model="whisper-1",
            file=f,
            response_format="verbose_json",
            timestamp_granularities=["segment"],
        )

    return result.model_dump()

# ---------------------------------------------------------------------------
# CLI usage: python transcribe.py --file calls/call_16/recording.mp3
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Transcribe an audio file with Whisper")
    parser.add_argument("--file", required=True, help="Path to audio file (.mp3 or .ogg)")
    parser.add_argument("--timestamps", action="store_true", help="Include segment timestamps")
    args = parser.parse_args()

    from dotenv import load_dotenv
    load_dotenv()

    path = Path(args.file)
    if not path.exists():
        print(f"File not found: {path}")
        exit(1)

    if args.timestamps:
        result = transcribe_file_with_timestamps(path)
        for seg in result.get("segments", []):
            start = seg["start"]
            end = seg["end"]
            text = seg["text"].strip()
            print(f"[{start:.1f}s – {end:.1f}s] {text}")
    else:
        text = transcribe_file(path)
        print(text)
