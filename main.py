"""
main.py
  - CLI entry point for Kyoka.

Usage:
  - Running a scenario: python main.py --scenario 01
  - Run a specific tier: python main.py --tier 1
  - Run all scenarios in order: python main.py --all
  - List available scenarios: python main.py --list

This script:
  1. Loads .env
  2. Starts the FastAPI server in a background thread
  3. Starts ngrok tunnel (if NGROK_URL not already set)
  4. Creates a bot.CallSession for the scenario
  5. Dials PGAI test line via Twilio REST API
  6. Waits for call to complete
  7. Repeats for next scenario

Note
  - Between calls, a configurable delay prevents rapid re-dialing.
"""

import os
import sys
import time
import logging
import argparse
import threading
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from twilio.rest import Client as TwilioClient

import bot
from scenarios import get_scenario, list_scenarios, SCENARIOS
import recorder


load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger(__name__)

PGAI_NUMBER = os.environ.get("PGAI_TEST_NUMBER", "+18054398008")
BETWEEN_CALL_DELAY = 15   # seconds between calls — avoid hammering the line
CALL_TIMEOUT = 300        # max seconds to wait for a call to complete (5 min)


# ---------------------------------------------------------------------------
# Server startup
# ---------------------------------------------------------------------------

def start_server(port: int = 8000) -> None:
    """Start FastAPI server in a background daemon thread."""
    from server import app
    config = uvicorn.Config(app, host="0.0.0.0", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    logger.info(f"Server started on port {port}")
    time.sleep(2)  


def get_ngrok_url() -> str:
    """
    Get the public ngrok URL.
    If NGROK_URL is set in .env, use that.
    Otherwise, read it from the ngrok local API.
    """
    env_url = os.environ.get("NGROK_URL", "").strip().rstrip("/")
    if env_url:
        logger.info(f"Using NGROK_URL from env: {env_url}")
        return env_url

    # Try to read from ngrok's local API (ngrok must already be running, set in .env)
    try:
        import httpx
        resp = httpx.get("http://localhost:4040/api/tunnels", timeout=5)
        tunnels = resp.json().get("tunnels", [])
        for tunnel in tunnels:
            if tunnel.get("proto") == "https":
                url = tunnel["public_url"].rstrip("/")
                logger.info(f"ngrok tunnel found: {url}")
                os.environ["NGROK_URL"] = url
                return url
        raise RuntimeError("No HTTPS tunnel found in ngrok API")
    except Exception as e:
        raise RuntimeError(
            f"Could not get ngrok URL: {e}\n"
            "Run 'ngrok http 8000' in a separate terminal and set NGROK_URL in .env"
        )


# ---------------------------------------------------------------------------
# Call management
# ---------------------------------------------------------------------------

def initiate_call(scenario_id: str, twilio_client: TwilioClient, base_url: str) -> str:
    """
    Create a bot session and dial the PGAI test line via Twilio.
    Returns the CallSid.
    """
    scenario = get_scenario(scenario_id)

    if scenario["tts_provider"] == "human":
        logger.info("Scenario 16 is a manual call — skipping automated dialing.")
        logger.info("Call +18054398008 from your personal phone and record separately.")
        return ""

    # Create session BEFORE the call so the webhook can find it
    temp_sid = f"TEMP_{scenario_id}_{int(time.time())}"
    session = bot.create_session(temp_sid, scenario)

    # Initiate the call
    # status_callback fires on call status changes (connected, completed, etc.)
    # url fires when call connects — this return TwiML to open the media stream
    call = twilio_client.calls.create(
        to=PGAI_NUMBER,
        from_=os.environ["TWILIO_PHONE_NUMBER"],
        url=f"{base_url}/call/connected",
        status_callback=f"{base_url}/call/status",
        status_callback_method="POST",
        status_callback_event=["initiated", "ringing", "answered", "completed"],
        record=False,   # recording is started via TwiML in /call/connected
        timeout=60,     # ring timeout
    )

    real_sid = call.sid
    logger.info(f"Call initiated: {real_sid} — Scenario {scenario_id}: {scenario['name']}")

    # Replace temp SID with real one
    bot._sessions[real_sid] = bot._sessions.pop(temp_sid)
    bot._sessions[real_sid].call_sid = real_sid

    return real_sid


def wait_for_call_completion(call_sid: str, timeout: int = CALL_TIMEOUT) -> bool:
    start = time.time()
    while time.time() - start < timeout:
        session = bot.get_session(call_sid)
        if session is None:
            logger.info(f"Call {call_sid[:8]} completed")
            return True
        if session.state == bot.CallState.COMPLETED:
            logger.info(f"Call {call_sid[:8]} reached COMPLETED state")
            return True
        time.sleep(2)

    # Timed out — save whatever transcript we have
    logger.warning(f"Call {call_sid[:8]} timed out after {timeout}s")
    session = bot.get_session(call_sid)
    if session:
        session.state = bot.CallState.COMPLETED
        recorder.save_all(session, duration_s=timeout, run_whisper=False)
        bot.remove_session(call_sid)
    return False


def run_scenario(scenario_id: str, twilio_client: TwilioClient, base_url: str) -> None:
    """Run a single scenario end to end."""
    scenario = get_scenario(scenario_id)
    print(f"\n{'='*60}")
    print(f"  Scenario {scenario_id}: {scenario['name']}")
    print(f"  Tier {scenario['tier']} | TTS: {scenario['tts_provider'].upper()}")
    print(f"{'='*60}\n")

    if scenario["tts_provider"] == "human":
        print("MANUAL CALL SCENARIO")
        print("  1. Call +18054398008 from your personal phone")
        print("  2. Record audio (OBS, QuickTime, or phone recording app)")
        print("  3. Save as calls/call_16_human_actor/recording.mp3")
        print("  4. Run: python transcribe.py --file calls/call_16_human_actor/recording.mp3")
        return

    call_sid = initiate_call(scenario_id, twilio_client, base_url)
    if not call_sid:
        return

    print(f"  Call SID: {call_sid}")
    print("  Waiting for call to complete...")

    completed = wait_for_call_completion(call_sid)

    if completed:
        slug = scenario["name"].lower().replace(" ", "_").replace("/", "_")
        call_dir = Path(os.environ.get("OUTPUT_DIR", "calls")) / f"call_{scenario_id}_{slug}"
        print(f"\n  Call complete — artifacts saved to {call_dir}/")
    else:
        print(f"\n  Call timed out")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args():
    parser = argparse.ArgumentParser(
        description="Kyoka — Automated voice testing bot for PGAI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python main.py --list                # show all scenarios
  python main.py --scenario 01        # run scenario 01
  python main.py --scenario 01 02 03  # run multiple scenarios
  python main.py --tier 1             # run all tier-1 scenarios
  python main.py --all                # run all scenarios in order
        """
    )
    parser.add_argument("--scenario", nargs="+", metavar="ID",
                        help="Scenario ID(s) to run (e.g. 01 08 13)")
    parser.add_argument("--tier", type=int, choices=[1, 2, 3, 4],
                        help="Run all scenarios in a specific tier")
    parser.add_argument("--all", action="store_true",
                        help="Run all scenarios in order")
    parser.add_argument("--list", action="store_true",
                        help="List available scenarios and exit")
    parser.add_argument("--port", type=int, default=8000,
                        help="FastAPI server port (default: 8000)")
    parser.add_argument("--delay", type=int, default=BETWEEN_CALL_DELAY,
                        help=f"Seconds between calls (default: {BETWEEN_CALL_DELAY})")
    return parser.parse_args()


def main():
    args = parse_args()

    if args.list:
        list_scenarios()
        return

    required = ["TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_PHONE_NUMBER",
                 "OPENAI_API_KEY", "DEEPGRAM_API_KEY", "ANTHROPIC_API_KEY"]
    missing = [k for k in required if not os.environ.get(k)]
    if missing:
        print(f"ERROR: Missing required environment variables: {', '.join(missing)}")
        print("Copy .env.example to .env and fill in your credentials.")
        sys.exit(1)

    if args.scenario:
        scenario_ids = args.scenario
    elif args.tier:
        scenario_ids = [sid for sid, s in SCENARIOS.items() if s["tier"] == args.tier]
    elif args.all:
        scenario_ids = list(SCENARIOS.keys())
    else:
        print("Specify --scenario, --tier, --all, or --list")
        print("Run 'python main.py --help' for usage.")
        sys.exit(1)

    # Skip scenario 16 unless explicitly selected
    if args.all or args.tier == 4:
        if "16" in scenario_ids and not (args.scenario and "16" in args.scenario):
            scenario_ids.remove("16")
            logger.info("Scenario 16 (human) skipped — call manually when ready")

    print(f"\nKyoka — PGAI Voice Testing Bot")
    print(f"Running {len(scenario_ids)} scenario(s): {', '.join(scenario_ids)}\n")

    start_server(port=args.port)
    base_url = get_ngrok_url()
    print(f"Public URL: {base_url}\n")

    twilio_client = TwilioClient(
        os.environ["TWILIO_ACCOUNT_SID"],
        os.environ["TWILIO_AUTH_TOKEN"],
    )

    for i, scenario_id in enumerate(scenario_ids):
        if i > 0:
            print(f"\nWaiting {args.delay}s before next call...")
            time.sleep(args.delay)

        try:
            run_scenario(scenario_id, twilio_client, base_url)
        except Exception as e:
            logger.error(f"Scenario {scenario_id} failed: {e}")
            print(f"\n  ✗ Scenario {scenario_id} failed: {e}")
            continue

    print(f"  Complete. Check calls/ directory for transcripts and recordings.")


if __name__ == "__main__":
    main()
