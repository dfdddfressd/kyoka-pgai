"""
server.py
  - FastAPI webhook server for Twilio call handling.

Architecture:
  - 1 Twilio media stream WebSocket per call (opened once, stays alive)
  - 1 Deepgram WebSocket per call (opened once, stays alive)
  - Audio gating: we stop forwarding Twilio audio to Deepgram while patient is speaking
  - Deepgram keepalive sent during Claude/TTS processing to prevent timeout
  - Patient audio served via public URL, played via Twilio calls.update() TwiML
  - After playback, stream resumes listening — no reconnect needed

This avoids the reconnect-per-turn pattern which wastes Twilio streaming minutes
and Deepgram API calls.
"""

import os
import json
import time
import base64
import asyncio
import logging
import threading
from pathlib import Path
from typing import Optional

import websockets
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from twilio.twiml.voice_response import VoiceResponse, Connect, Stream
from twilio.rest import Client as TwilioClient

import bot
import tts
import recorder
from transcribe import parse_deepgram_response, build_deepgram_ws_url

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logging.getLogger("server").setLevel(logging.INFO)
logging.getLogger("bot").setLevel(logging.INFO)
logging.getLogger("twilio.http_client").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)

app = FastAPI(title="Kyoka — PGAI Voice Testing Bot")

AUDIO_DIR = Path("audio_cache")
AUDIO_DIR.mkdir(exist_ok=True)
app.mount("/audio", StaticFiles(directory=str(AUDIO_DIR)), name="audio")


# ---------------------------------------------------------------------------
# Twilio helpers
# ---------------------------------------------------------------------------

_twilio: Optional[TwilioClient] = None


def get_twilio() -> TwilioClient:
    global _twilio
    if _twilio is None:
        _twilio = TwilioClient(
            os.environ["TWILIO_ACCOUNT_SID"],
            os.environ["TWILIO_AUTH_TOKEN"],
        )
    return _twilio


def get_base_url() -> str:
    url = os.environ.get("NGROK_URL", "").rstrip("/")
    if not url:
        raise RuntimeError("NGROK_URL not set in environment")
    return url


# ---------------------------------------------------------------------------
# TwiML builders
# ---------------------------------------------------------------------------

def twiml_open_stream(call_sid: str) -> str:
    """
    Opens ONE media stream for the entire call.
    Stream stays open until call ends — no reconnects per turn.
    """
    base_url = get_base_url()
    ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://")

    resp = VoiceResponse()
    connect = Connect()
    stream = Stream(url=f"{ws_url}/call/stream/{call_sid}")
    connect.append(stream)
    resp.append(connect)
    # Pause holds the call alive while the stream handles everything
    resp.pause(length=300)
    return str(resp)


def twiml_play_audio(audio_url: str, call_sid: str) -> str:
    base_url = get_base_url()
    ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://")

    resp = VoiceResponse()
    resp.play(audio_url)
    # Reopen stream after playback — Twilio reconnects to our WebSocket
    connect = Connect()
    stream = Stream(url=f"{ws_url}/call/stream/{call_sid}")
    connect.append(stream)
    resp.append(connect)
    resp.pause(length=300)
    return str(resp)

def twiml_hangup() -> str:
    resp = VoiceResponse()
    resp.hangup()
    return str(resp)


def update_call_twiml(call_sid: str, twiml: str) -> None:
    try:
        get_twilio().calls(call_sid).update(twiml=twiml)
    except Exception as e:
        logger.error(f"TwiML update failed: {e}")


# ---------------------------------------------------------------------------
# Webhook: call connected
# ---------------------------------------------------------------------------

@app.post("/call/connected")
async def call_connected(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid", "unknown")
    logger.info(f"Call connected: {call_sid[:8]}")

    session = bot.get_session(call_sid)
    if not session:
        logger.error(f"No session for {call_sid} — hanging up")
        return PlainTextResponse(twiml_hangup(), media_type="application/xml")

    wait = 0
    while session.state == bot.CallState.PATIENT_SPEAKING and wait < 10:
        await asyncio.sleep(0.5)
        wait += 1
    session.state = bot.CallState.AGENT_SPEAKING
    session.start_time = time.time()

    # Start recording via REST — avoids conflict with <Stream> in TwiML
    try:
        get_twilio().calls(call_sid).recordings.create(
            recording_status_callback=f"{get_base_url()}/call/recording",
            recording_status_callback_method="POST",
            recording_channels="dual",

        )
    except Exception as e:
        logger.warning(f"Recording start failed: {e}")

    return PlainTextResponse(twiml_open_stream(call_sid), media_type="application/xml")



# ---------------------------------------------------------------------------
# WebSocket: single persistent stream per call
# ---------------------------------------------------------------------------

@app.websocket("/call/stream/{call_sid}")
async def call_stream(websocket: WebSocket, call_sid: str):
    await websocket.accept()

    session = bot.get_session(call_sid)
    if not session:
        await websocket.close()
        return

    # If patient is still speaking (audio playing), wait before listening
    # This prevents transcribing the tail end of our own TTS playback
    if session.state == bot.CallState.PATIENT_SPEAKING:
        await asyncio.sleep(2.0)
        session.state = bot.CallState.AGENT_SPEAKING

    logger.debug(f"Stream opened: {call_sid[:8]}")

    try:
        async with websockets.connect(
            build_deepgram_ws_url(),
            extra_headers={"Authorization": f"Token {os.environ['DEEPGRAM_API_KEY']}"},
            ping_interval=10,
        ) as dg_ws:

            logger.debug(f"Deepgram connected: {call_sid[:8]}")

            async def send_to_deepgram():
                try:
                    async for message in websocket.iter_text():
                        data = json.loads(message)
                        event = data.get("event")
                        if event == "media":
                            if session.state == bot.CallState.AGENT_SPEAKING:
                                audio_bytes = base64.b64decode(data["media"]["payload"])
                                await dg_ws.send(audio_bytes)

                        elif event == "stop":
                            logger.debug(f"Stream stop: {call_sid[:8]}")
                            try:
                                await dg_ws.send(json.dumps({"type": "CloseStream"}))
                            except Exception:
                                pass
                            break
                except WebSocketDisconnect:
                    pass
                except Exception as e:
                    logger.error(f"send_to_deepgram error: {e}")

            async def receive_from_deepgram():
                pending_transcript = ""
                last_final_time = 0.0

                async def flush_if_ready():
                    nonlocal pending_transcript, last_final_time
                    while True:
                        await asyncio.sleep(0.3)
                        # Send keepalive to prevent Deepgram timeout
                        try:
                            await dg_ws.send(json.dumps({"type": "KeepAlive"}))
                        except Exception:
                            break
                        if (pending_transcript and
                            time.time() - last_final_time > 2.0 and
                            session.state == bot.CallState.AGENT_SPEAKING):
                            utterance = pending_transcript.strip()
                            pending_transcript = ""
                            if utterance:
                                logger.debug(f"Agent: {utterance[:80]}")
                                await _handle_agent_turn(call_sid, session, utterance, dg_ws)

                flush_task = asyncio.create_task(flush_if_ready())

                try:
                    async for dg_message in dg_ws:
                        data = json.loads(dg_message)
                        if data.get("type") != "Results":
                            continue
                        if not data.get("is_final"):
                            continue

                        transcript, _ = parse_deepgram_response(data)
                        if transcript:
                            pending_transcript += " " + transcript
                            last_final_time = time.time()

                except Exception as e:
                    logger.error(f"Deepgram receive error: {e}")
                finally:
                    flush_task.cancel()

                       
            await asyncio.gather(send_to_deepgram(), receive_from_deepgram())

    except Exception as e:
        logger.error(f"Stream error {call_sid[:8]}: {e}")
    finally:
        logger.info(f"Stream closed: {call_sid[:8]}")

# ---------------------------------------------------------------------------
# Turn handler
# ---------------------------------------------------------------------------

async def _handle_agent_turn(
    call_sid: str,
    session: bot.CallSession,
    agent_text: str,
    dg_ws,
) -> None:
    if session.state in (bot.CallState.ENDING, bot.CallState.COMPLETED):
        return

    session.state = bot.CallState.PROCESSING
    session.elapsed_s = time.time() - (session.start_time or time.time())

    async def keepalive():
        while session.state == bot.CallState.PROCESSING:
            try:
                await dg_ws.send(json.dumps({"type": "KeepAlive"}))
            except Exception:
                break
            await asyncio.sleep(2.0)

    ka_task = asyncio.create_task(keepalive())
    try:
        patient_text = bot.generate_patient_response(session, agent_text)
    finally:
        ka_task.cancel()

    if not patient_text or session.scenario["tts_provider"] == "human":
        session.state = bot.CallState.AGENT_SPEAKING
        return

    try:
        session.state = bot.CallState.PATIENT_SPEAKING

        audio_path = tts.synthesize(
            patient_text,
            provider=session.scenario["tts_provider"],
            voice=session.scenario.get("tts_voice"),
        )

        audio_url = f"{get_base_url()}/audio/{audio_path.name}"

        # Schedule cleanup
        asyncio.create_task(_delayed_cleanup(audio_path, delay=60.0))

        # Inject TwiML — this closes current stream, plays audio, opens new stream
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(
            None, update_call_twiml, call_sid, twiml_play_audio(audio_url, call_sid)
        )

        # Set state to AGENT_SPEAKING so the NEW stream knows to start listening
        session.state = bot.CallState.AGENT_SPEAKING

    except Exception as e:
        logger.error(f"Patient turn error: {e}")
        session.state = bot.CallState.AGENT_SPEAKING

    if session.state == bot.CallState.ENDING:
        await asyncio.sleep(2)
        await _end_call(call_sid, session)

async def _delayed_cleanup(path: Path, delay: float = 15.0) -> None:
    await asyncio.sleep(delay)
    tts.cleanup_audio(path)


async def _end_call(call_sid: str, session: bot.CallSession) -> None:
    logger.info(f"Ending call: {call_sid[:8]}")
    session.state = bot.CallState.COMPLETED
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, update_call_twiml, call_sid, twiml_hangup())

    duration = time.time() - session.start_time if session.start_time else None

    # Wait for recording callback before saving
    await asyncio.sleep(30)

    def _save():
        time.sleep(30)  # wait for recording callback
        recorder.save_all(session, duration_s=duration)
        bot.remove_session(call_sid)


    await loop.run_in_executor(None, _save)


# ---------------------------------------------------------------------------
# Webhooks: recording + status
# ---------------------------------------------------------------------------

@app.post("/call/recording")
async def call_recording(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    recording_url = form.get("RecordingUrl")
    recording_sid = form.get("RecordingSid")
    logger.info(f"Recording ready: {call_sid[:8] if call_sid else '?'}")

    session = bot.get_session(call_sid) if call_sid else None
    if session:
        session.recording_url = recording_url
        session.recording_sid = recording_sid

    return PlainTextResponse("OK")


@app.post("/call/status")
async def call_status(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    status = form.get("CallStatus")
    duration = form.get("CallDuration")
    logger.info(f"Call status: {call_sid[:8] if call_sid else '?'} — {status} ({duration}s)")

    if status in ("completed", "failed", "busy", "no-answer"):
        session = bot.get_session(call_sid) if call_sid else None
        if session and session.state != bot.CallState.COMPLETED:
            session.state = bot.CallState.COMPLETED
            duration_s = float(duration) if duration else None

            def _save():
                recorder.save_all(session, duration_s=duration_s)
                bot.remove_session(call_sid)

            threading.Thread(target=_save, daemon=True).start()

    return PlainTextResponse("OK")


@app.get("/health")
async def health():
    return {"status": "ok", "sessions": len(bot._sessions)}