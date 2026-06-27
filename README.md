# Kyoka

Automated voice testing framework for healthcare AI agents. Simulates 16 patient caller personas, ranging from routine scheduling to child emergencies and mental health crisis signals, against a production voice AI to find bugs and evaluate quality.

---

## Setup

**Requirements:** Python 3.11+, ngrok hosting, a Twilio account with a US phone number, and API keys for Anthropic, OpenAI, Deepgram, and ElevenLabs.

```bash
# 1. Clone and install
git clone https://github.com/dfdddfressd/pgai-kyoka
cd pgai-kyoka
pip install -r requirements.txt

# 2. Configure credentials
cp .env.example .env
# Fill in all API keys in .env

# 3. Start ngrok tunnel (in a separate terminal)
ngrok http 8000
# Copy the https://xxxx.ngrok.io URL into NGROK_URL in your .env

# 4. Run
python main.py --scenario 01
```

---

## Usage

```bash
# List all 16 scenarios
python main.py --list

# Run a single scenario
python main.py --scenario 01

# Run multiple scenarios
python main.py --scenario 01 02 03

# Run a full tier
python main.py --tier 1    # baseline (scenarios 01-03)
python main.py --tier 2    # standard edge cases (04-08)
python main.py --tier 3    # stress tests (09-11)
python main.py --tier 4    # vulnerable populations (12-15)

# Run everything (skips scenario 16 — manual call)
python main.py --all

```

## Scenarios

16 patient personas across 4 tiers — from routine scheduling and medication refills to a child emergency, ESL caller, and embedded mental health crisis signals. Run `python main.py --list` for the full list.

---

## Output Structure

Each call generates a directory in `calls/`:

```
calls/
  call_01_simple_scheduling/
    recording.mp3          # dual-channel Twilio recording (both sides)
    transcript.txt         # real-time conversation log
    transcript_whisper.txt # Whisper post-processed transcript
    metadata.json          # scenario, duration, turn count, bug observations
```

---

## Architecture

See [architecture.md](architecture.md) for the full design writeup.

---

## Environment Variables

See [.env.example](.env.example) for all required variables with descriptions.

---

## Bug Report

See [bug_report.md](bug_report.md) for documented issues found during testing.
