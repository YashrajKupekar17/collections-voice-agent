"""Warm transfer: put the borrower through to a person, who hears the handoff card first.

Twilio's call-screening pattern. The bot updates the live call with transfer TwiML (that ends the media stream
and runs the new instructions): <Dial> the team's number with a timeout, and a <Number url> that plays the
whisper to the colleague before the borrower is connected. The whisper ends with "press any key to take this
call", so a phone that answers by itself (voicemail) never gets the borrower. If nobody accepts, the <Dial>
action tells the borrower when the team will call back, and an SMS with the reference goes out.

Run (public through a tunnel, like the bot):  uv run uvicorn voice.handoff:app --port 7861
Config: HANDOFF_BASE_URL (this app's public https URL), TEAM_NUMBERS ('{"collections": "+91...", ...}').
"""

import json
import os
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request, Response

from compliance.escalation import TEAM_TZ, route, team_open

DIAL_TIMEOUT_SECS = 20
ACCEPT_TIMEOUT_SECS = 8
HANDOFF_LINE = ("I'm connecting you to a colleague from our team now. I've shared what you told me, "
                "so you won't need to repeat it. Please stay on the line.")
REASON_WORDS = {"distress": "the borrower may be in distress", "human_requested": "the borrower asked for a person",
                "hardship": "hardship", "dispute": "a dispute", "fraud": "a fraud claim"}


HELPLINE = {"IN": "If you need to talk to someone right now, you can call Tele-MANAS on 14416, free, any time.",
            "US": "If you need to talk to someone right now, you can call or text 988, any time."}


def handoff_line(reason, jurisdiction="IN"):
    """What code says before the transfer. With distress the helpline comes first, whatever happens next."""
    return f"{HELPLINE[jurisdiction]} {HANDOFF_LINE}" if reason == "distress" else HANDOFF_LINE


def team_number(team):
    return json.loads(os.environ.get("TEAM_NUMBERS", "{}")).get(team)


def should_transfer(reason, now, call_sid):
    """Warm route, the team is working, this is a phone call, and the team has a number to ring."""
    kind, team, _ = route(reason)
    return kind == "warm" and team_open(now) and bool(call_sid) and bool(team_number(team))


def transfer_twiml(base_url, escalation_id, number, caller_id):
    return ("<Response>"
            f'<Dial timeout="{DIAL_TIMEOUT_SECS}" callerId="{escape(caller_id)}" '
            f'action="{base_url}/handoff/after/{escalation_id}">'
            f'<Number url="{base_url}/handoff/whisper/{escalation_id}">{escape(number)}</Number>'
            "</Dial></Response>")


def card_speech(card):
    """The card as ~20 seconds of speech for the colleague. Facts first; the AI's summary is called that."""
    parts = [f"Handover from the AI assistant: {REASON_WORDS.get(card['reason'], card['reason'].replace('_', ' '))}.",
             "The caller is verified." if card["verified"] else "The caller is NOT verified. Don't discuss the account."]
    if card.get("account"):
        a = card["account"]
        parts.append(f"Overdue {a.get('overdue')} {a.get('currency', '')}, {a.get('dpd')} days past due.")
    if card.get("borrower_said"):
        parts.append(f'They just said: "{card["borrower_said"][-1]}"')
    if card.get("promises"):
        parts.append("A promise to pay was recorded on this call.")
    if card.get("refused"):
        parts.append("They asked for things the assistant refused: "
                     + ", ".join(sorted({r["asked"].replace("_", " ") for r in card["refused"]})) + ".")
    if card.get("flags"):
        parts.append("Flags: " + ", ".join(f.replace("_", " ") for f in card["flags"]) + ".")
    parts.append(f"The assistant's summary: {card['ai_summary']}")
    return " ".join(parts)


def whisper_twiml(card, base_url, escalation_id):
    return ("<Response>"
            f'<Gather numDigits="1" timeout="{ACCEPT_TIMEOUT_SECS}" action="{base_url}/handoff/accept/{escalation_id}">'
            f"<Say>{escape(card_speech(card))}</Say><Say>Press any key to take this call.</Say>"
            "</Gather><Hangup/></Response>")


def fallback_line(due_at):
    local = due_at.astimezone(ZoneInfo(TEAM_TZ))
    return (f"I'm sorry, our team couldn't take your call just now. Someone will call you back by "
            f"{local:%-I %p on %A}. We'll send you a text with your reference.")


# --- The web app Twilio calls ------------------------------------------------------------------------------

app = FastAPI()


def twiml(body):
    return Response(content=body, media_type="application/xml")


async def from_twilio(request):
    """Twilio signs webhooks with the account's auth token; anything else is refused (TWILIO_VALIDATE=off locally)."""
    if os.environ.get("TWILIO_VALIDATE") == "off":
        return True
    from twilio.request_validator import RequestValidator

    form = dict(await request.form())
    url = os.environ["HANDOFF_BASE_URL"] + request.url.path
    return RequestValidator(os.environ["TWILIO_AUTH_TOKEN"]).validate(
        url, form, request.headers.get("x-twilio-signature", ""))


@app.post("/handoff/whisper/{escalation_id}")
async def whisper(escalation_id: int, request: Request):
    if not await from_twilio(request):
        return Response(status_code=403)
    from db.migrate import pool

    with pool().connection() as conn:
        card = conn.execute("SELECT card FROM escalation WHERE id = %s", (escalation_id,)).fetchone()[0]
    return twiml(whisper_twiml(card, os.environ["HANDOFF_BASE_URL"], escalation_id))


@app.post("/handoff/accept/{escalation_id}")
async def accept(escalation_id: int, request: Request):
    """The colleague pressed a key: mark it transferred and let Twilio connect the call (empty TwiML)."""
    if not await from_twilio(request):
        return Response(status_code=403)
    from db.migrate import pool

    with pool().connection() as conn:
        conn.execute("UPDATE escalation SET transferred = true WHERE id = %s", (escalation_id,))
    return twiml("<Response/>")


@app.post("/handoff/after/{escalation_id}")
async def after(escalation_id: int, request: Request):
    """The <Dial> ended. Accepted: nothing more to say. Not accepted: tell the borrower when we'll call back,
    and queue the SMS with the reference (outbox)."""
    if not await from_twilio(request):
        return Response(status_code=403)
    from psycopg.types.json import Jsonb

    from db.migrate import pool

    with pool().connection() as conn, conn.transaction():
        transferred, due = conn.execute("SELECT transferred, due_at FROM escalation WHERE id = %s",
                                        (escalation_id,)).fetchone()
        if transferred:
            return twiml("<Response/>")
        conn.execute("INSERT INTO outbox (idempotency_key, kind, payload) VALUES (%s, 'escalation_sms', %s) "
                     "ON CONFLICT (idempotency_key) DO NOTHING",
                     (f"escalation-{escalation_id}-sms", Jsonb({"escalation_id": escalation_id})))
    return twiml(f"<Response><Say>{escape(fallback_line(due))}</Say><Hangup/></Response>")
