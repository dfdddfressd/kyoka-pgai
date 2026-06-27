"""
recorder.py 
  - Save call artifacts after each call completes.

Per-call output structure:
  calls/
    call_01_simple_scheduling/
      recording.mp3             Twilio dual-channel recording (both sides)
      rawtranscript.txt         formatted conversation transcript
      keytranscript.txt         Whisper-cleaned version (post-call)
      metadata.json             scenario, duration, turn count, timestamps

Twilio's dual-channel recording captures:
  channel 0 = outbound audio (patient bot)
  channel 1 = inbound audio (PGAI agent)
This gives us both sides in a single file.
"""

import os
import json
import time
import logging
import httpx
from pathlib import Path

from bot import CallSession

logger = logging.getLogger(__name__)

OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "calls"))

def _poll_for_recording(session: CallSession, max_wait: int = 60) -> Path | None:
    """Poll Twilio API for recording if callback didn't fire in time."""
    account_sid = os.environ["TWILIO_ACCOUNT_SID"]
    auth_token = os.environ["TWILIO_AUTH_TOKEN"]

    logger.info(f"Polling Twilio for recording: {session.call_sid[:8]}")

    for attempt in range(6):
        try:
            with httpx.Client(auth=(account_sid, auth_token), timeout=15) as client:
                resp = client.get(
                    f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Recordings.json",
                    params={"CallSid": session.call_sid},
                )
                data = resp.json()
                recordings = data.get("recordings", [])
                if recordings:
                    recording = recordings[0]
                    session.recording_url = f"https://api.twilio.com{recording['uri'].replace('.json', '')}"
                    session.recording_sid = recording["sid"]
                    return download_recording(session)
        except Exception as e:
            logger.warning(f"Poll attempt {attempt+1} failed: {e}")

        time.sleep(10)

    logger.warning(f"No recording found after polling for {session.call_sid[:8]}")
    return None


def _call_dir(session: CallSession) -> Path:
    """Return the output directory for this call, creating it if needed."""
    slug = session.scenario["name"].lower().replace(" ", "_").replace("/", "_")
    name = f"call_{session.scenario_id}_{slug}"
    d = OUTPUT_DIR / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_transcript(session: CallSession) -> Path:
    """Write the conversation transcript to disk."""
    d = _call_dir(session)
    path = d / "transcript.txt"
    path.write_text(session.to_transcript_text(), encoding="utf-8")
    logger.info(f"Transcript saved: {path}")
    return path


def save_metadata(session: CallSession, duration_s: float | None = None) -> Path:
    """Write call metadata as JSON."""
    d = _call_dir(session)
    path = d / "metadata.json"

    meta = {
        "scenario_id": session.scenario_id,
        "scenario_name": session.scenario["name"],
        "scenario_tier": session.scenario["tier"],
        "call_sid": session.call_sid,
        "tts_provider": session.scenario["tts_provider"],
        "turn_count": session.turn_count,
        "duration_s": duration_s,
        "recording_url": session.recording_url,
        "recording_sid": session.recording_sid,
        "observations": session.observations,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

    path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    logger.info(f"Metadata saved: {path}")
    return path


def download_recording(session: CallSession) -> Path | None:
    """
    Download the Twilio recording as MP3 and save to the call directory.
    Twilio makes recordings available ~30s after call end.
    Retries up to 5 times with backoff.
    """
    if not session.recording_url:
        logger.warning(f"No recording URL for {session.call_sid}")
        return None

    d = _call_dir(session)
    out_path = d / "recording.mp3"

    account_sid = os.environ["TWILIO_ACCOUNT_SID"]
    auth_token = os.environ["TWILIO_AUTH_TOKEN"]

    # Twilio recording URLs require auth and need .mp3 suffix
    url = session.recording_url
    if not url.endswith(".mp3"):
        url = url + ".mp3"

    for attempt in range(5):
        try:
            with httpx.Client(auth=(account_sid, auth_token), timeout=30) as client:
                resp = client.get(url)
                if resp.status_code == 200:
                    out_path.write_bytes(resp.content)
                    logger.info(f"Recording saved: {out_path} ({len(resp.content)//1024}KB)")
                    return out_path
                elif resp.status_code == 404:
                    wait = 10 * (attempt + 1)
                    logger.info(f"Recording not ready yet, waiting {wait}s (attempt {attempt+1}/5)")
                    time.sleep(wait)
                else:
                    logger.error(f"Recording download failed: HTTP {resp.status_code}")
                    return None
        except Exception as e:
            logger.error(f"Recording download error: {e}")
            time.sleep(10)

    logger.error(f"Recording download failed after 5 attempts for {session.call_sid}")
    return None


def save_whisper_transcript(session: CallSession, recording_path: Path) -> Path | None:
    """
    Run Whisper on the downloaded recording and save a cleaned transcript.
    This runs post-call as a separate pass.
    """
    try:
        from transcribe import transcribe_file
        text = transcribe_file(recording_path)
        d = _call_dir(session)
        path = d / "transcript_whisper.txt"
        path.write_text(text, encoding="utf-8")
        logger.info(f"Whisper transcript saved: {path}")
        return path
    except Exception as e:
        logger.error(f"Whisper transcription failed: {e}")
        return None


def save_all(session: CallSession, duration_s: float | None = None, run_whisper: bool = True) -> dict:
    logger.info(f"Saving artifacts for {session.call_sid[:8]} — Scenario {session.scenario_id}")

    transcript_path = save_transcript(session)
    metadata_path = save_metadata(session, duration_s)

    recording_path = None
    if session.recording_url:
        time.sleep(30)
        recording_path = download_recording(session)
    else:
        recording_path = _poll_for_recording(session)

    whisper_path = None
    if run_whisper and recording_path:
        whisper_path = save_whisper_transcript(session, recording_path)
    return {
        "transcript": str(transcript_path),
        "metadata": str(metadata_path),
        "recording": str(recording_path) if recording_path else None,
        "whisper_transcript": str(whisper_path) if whisper_path else None,
    }
