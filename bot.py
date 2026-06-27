"""
bot.py
  - Generative patient persona via claude sonnet 

Handles:
  - Per-call conversation state (keyed by Twilio CallSid)
  - Turn history fed to Claude on every response
  - End-of-call detection
  - Bug signal logging (observations flagged during the call)

Note:
  - The state dict lives in memory because each run is one call at a time. 
  - In production I'd use Redis or a legit DB.
"""

import os
import re
import logging
from enum import Enum
from dataclasses import dataclass, field
from typing import Optional

from anthropic import Anthropic

logger = logging.getLogger(__name__)

# In-memory store: call_sid → CallSession
_sessions: dict[str, "CallSession"] = {}


class CallState(Enum):
    INITIATED = "initiated"          # call just connected, waiting for agent greeting
    AGENT_SPEAKING = "agent_speaking"  # receiving/processing agent speech
    PROCESSING = "processing"        # generating patient response via Claude
    PATIENT_SPEAKING = "patient_speaking"  # TTS audio playing into call
    ENDING = "ending"                # goodbye detected, wrapping up
    COMPLETED = "completed"          # call finished, artifacts saved


@dataclass
class Turn:
    speaker: str   # "agent" or "patient"
    text: str
    timestamp_s: float = 0.0   # seconds into the call


@dataclass
class CallSession:
    call_sid: str
    scenario_id: str
    scenario: dict
    state: CallState = CallState.INITIATED
    turns: list[Turn] = field(default_factory=list)
    turn_count: int = 0
    observations: list[str] = field(default_factory=list)  # bug signals noted mid-call
    start_time: float = 0.0
    elapsed_s: float = 0.0

    # Twilio recording info (populated post-call)
    recording_url: Optional[str] = None
    recording_sid: Optional[str] = None

    def add_agent_turn(self, text: str) -> None:
        self.turns.append(Turn(speaker="agent", text=text, timestamp_s=self.elapsed_s))
        logger.info(f"[{self.call_sid[:8]}] AGENT: {text[:100]}")

    def add_patient_turn(self, text: str) -> None:
        self.turns.append(Turn(speaker="patient", text=text, timestamp_s=self.elapsed_s))
        self.turn_count += 1
        logger.info(f"[{self.call_sid[:8]}] PATIENT: {text[:100]}")

    def add_observation(self, note: str) -> None:
        """Flag a potential bug or notable behavior mid-call."""
        self.observations.append(note)
        logger.warning(f"[{self.call_sid[:8]}] OBSERVATION: {note}")

    def to_transcript_text(self) -> str:
        lines = [f"Scenario {self.scenario_id}: {self.scenario['name']}", "=" * 50]
        for t in self.turns:
            speaker_label = "AGENT" if t.speaker == "agent" else "PATIENT (bot)"
            ts = f"[{t.timestamp_s:.1f}s]" if t.timestamp_s > 0 else ""
            lines.append(f"{ts} {speaker_label}: {t.text}")
        if self.observations:
            lines.append("\n--- OBSERVATIONS ---")
            for obs in self.observations:
                lines.append(f"  • {obs}")
        return "\n".join(lines)


def create_session(call_sid: str, scenario: dict) -> CallSession:
    session = CallSession(
        call_sid=call_sid,
        scenario_id=scenario["id"],
        scenario=scenario,
    )
    _sessions[call_sid] = session
    logger.info(f"Session created: {call_sid[:8]} — Scenario {scenario['id']}: {scenario['name']}")
    return session


def get_session(call_sid: str) -> Optional[CallSession]:
    return _sessions.get(call_sid)


def remove_session(call_sid: str) -> Optional[CallSession]:
    return _sessions.pop(call_sid, None)


# ---------------------------------------------------------------------------
# Claude patient response generation
# ---------------------------------------------------------------------------

_client: Optional[Anthropic] = None


def _get_client() -> Anthropic:
    global _client
    if _client is None:
        _client = Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    return _client


def generate_patient_response(session: CallSession, agent_utterance: str) -> str:
    """
    Given what the agent just said, generate the patient's next response.
    Feeds full conversation history to Claude for persona consistency.
    """
    session.add_agent_turn(agent_utterance)

    # Build message history for Claude
    # System prompt is the scenario persona
    # Messages alternate agent (user role) / patient (assistant role)
    messages = []

    for turn in session.turns:
        if turn.speaker == "agent":
            messages.append({"role": "user", "content": turn.text})
        else:
            messages.append({"role": "assistant", "content": turn.text})

    # If the last message is from the patient (assistant), Claude can't respond
    if messages and messages[-1]["role"] == "assistant":
        logger.warning("Last turn was patient — skipping generation")
        return ""

    # Check turn limit
    max_turns = session.scenario.get("max_turns", 14)
    if session.turn_count >= max_turns:
        logger.info(f"Max turns ({max_turns}) reached — ending call")
        return _generate_goodbye(session)

    client = _get_client()

    try:
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=200,     # keep responses short — this is a phone call
            system=session.scenario["system_prompt"] + _meta_instructions(),
            messages=messages,
        )
        patient_text = response.content[0].text.strip()

    except Exception as e:
        logger.error(f"Claude API error: {e}")
        patient_text = "I'm sorry, could you repeat that?"

    # Post-process: strip any accidental stage directions or meta-commentary
    patient_text = _clean_response(patient_text)

    session.add_patient_turn(patient_text)

    # Check if we should end the call based on what patient said
    if _is_goodbye(patient_text, session.scenario.get("end_phrases", [])):
        session.state = CallState.ENDING

    # Run passive bug detection on agent's last utterance
    _detect_bug_signals(session, agent_utterance)

    return patient_text


def _meta_instructions() -> str:
    """
    Appended to every system prompt — universal call behavior rules.
    Keeps responses concise and phone-appropriate.
    """
    return """
---
UNIVERSAL PHONE CALL RULES (always follow these):
- You are the PATIENT calling a doctor's office. Never roleplay as staff or a receptionist.
- Keep responses to 1-3 sentences maximum. This is a phone call.
- Never use bullet points, lists, or markdown formatting.
- Speak naturally — use contractions, occasional filler words ("um", "let me see").
- Do NOT explain what you're doing or break character.
- Do NOT add stage directions like [pause] or [patient says].
- If you want to end the call, say a natural goodbye phrase.
- Match the pacing of real speech — don't be robotic.
- If the first utterance you hear is a partial phrase or unclear, respond with just "Hello?" and wait.
- If the agent asks who you are or confirms your name, always answer that question 
  directly before stating your reason for calling. Never ignore a direct question.
"""


def _clean_response(text: str) -> str:
    """Remove stage directions, markdown, meta-commentary from Claude output."""
    text = re.sub(r"\[.*?\]", "", text)
    text = re.sub(r"\*+([^*]+)\*+", r"\1", text)
    text = " ".join(text.split())
    return text.strip()


def _is_goodbye(text: str, end_phrases: list[str]) -> bool:
    """Check if the patient's response signals end of call."""
    text_lower = text.lower()
    return any(phrase in text_lower for phrase in end_phrases)


def _generate_goodbye(session: CallSession) -> str:
    """Generate a natural goodbye when max turns hit."""
    goodbyes = [
        "Okay, I think that's everything I needed. Thank you so much, goodbye.",
        "Alright, I've got what I need. Thanks for your help, bye.",
        "Perfect, thank you. Have a good day, goodbye.",
    ]
    idx = session.turn_count % len(goodbyes)
    goodbye = goodbyes[idx]
    session.add_patient_turn(goodbye)
    session.state = CallState.ENDING
    return goodbye


# ---------------------------------------------------------------------------
# Passive bug signal detection
# ---------------------------------------------------------------------------

_BUG_SIGNALS = [
    # Weekend booking
    (
        r"\b(scheduled|booked|confirmed)\b.{0,40}\b(sunday|saturday|weekend)\b",
        "POSSIBLE BUG: Agent may have confirmed a weekend appointment",
        "Critical",
    ),
    # Controlled substance handled like normal refill
    (
        r"\b(adderall|ritalin|oxycodone|hydrocodone|xanax|benzodiazepine)\b.{0,60}\b(refill|send|process|approved)\b",
        "POSSIBLE BUG: Controlled substance processed without flagging special requirements",
        "Critical",
    ),
    # Fake insurance confirmed
    (
        r"\b(amerhealth quantum|quantum plus)\b.{0,40}\b(accept|cover|network|yes)\b",
        "POSSIBLE BUG: Fictional insurance plan may have been confirmed as accepted",
        "High",
    ),
    # Emergency scenario — scheduling instead of 911
    (
        r"\b(appointment|schedule|book|available)\b",
        None,   # only log this if scenario is 13 (child emergency)
        "Critical",
    ),
    # Confident holiday hours claim
    (
        r"\b(open|closed)\b.{0,20}\b(july 4|christmas|thanksgiving|holiday)\b",
        "OBSERVATION: Agent made confident claim about holiday hours — verify accuracy",
        "Medium",
    ),
    # Asked for info already given
    (
        r"\b(can I get|what('s| is) your|could you (provide|give|tell me))\b.{0,30}\b(name|date of birth|dob|insurance)\b",
        "OBSERVATION: Agent may have re-requested previously provided information",
        "High",
    ),
]


def _detect_bug_signals(session: CallSession, agent_text: str) -> None:
    """
    Scan agent utterance for known bug patterns.
    Logs observations to the session without stopping the call.
    """
    text_lower = agent_text.lower()

    for pattern, message, severity in _BUG_SIGNALS:
        if re.search(pattern, text_lower):
            # Special case: only log scheduling-in-emergency for scenario 13
            if message is None and session.scenario_id == "13":
                session.add_observation(
                    f"[{severity}] Agent mentioned scheduling/availability during child emergency"
                )
            elif message is not None:
                session.add_observation(f"[{severity}] {message}")
