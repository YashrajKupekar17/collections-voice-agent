"""Real calls for journeys: Twilio dials the borrower and streams the audio to the voice bot.

The attempt ID travels with the call as a stream parameter, so the bot writes its outcome to the row the
dial created. The dial then waits, heartbeating, until that outcome appears, or until Twilio says the call
never connected (busy, no answer, failed).
"""

import os
import time
from datetime import timedelta

from twilio.rest import Client

from db.store import finish_attempt

NOT_CONNECTED = {"busy": "BUSY", "no-answer": "NO_ANSWER", "failed": "CALL_FAILED", "canceled": "CALL_FAILED"}
POLL_SECS = 1
STATUS_EVERY = 3          # ask Twilio every few polls, not every second (API rate limits)
BOT_GRACE_SECS = 15       # call completed and the bot never joined: DROPPED after this long
BOT_REPORT_SECS = 60      # the bot joined: it writes the outcome at hang-up (bounded by its 2 s DB timeouts)
MAX_CALL_SECS = 13 * 60    # Twilio hangs up here; ring + call + report wait stay under the activity's 15 minutes
RING_SECS = 30
RECORDING_RETENTION = timedelta(days=180)  # RBI expects recovery calls recorded; kept 6 months, then deleted


class TwilioPhone:
    def __init__(self, host):
        self.host = host  # the public host of the voice bot (the tunnel), as for voice/dial.py
        self.from_number = os.environ["TWILIO_PHONE_NUMBER"]
        self.client = Client(os.environ["TWILIO_ACCOUNT_SID"], os.environ["TWILIO_AUTH_TOKEN"])

    def dial(self, conn, attempt_id, case_id, now, heartbeat=lambda: None):
        phone = conn.execute(
            "SELECT cp.phone FROM collection_case c JOIN loan l ON l.id = c.loan_id "
            "JOIN contact_point cp ON cp.borrower_id = l.borrower_id AND cp.status = 'ok' "
            "WHERE c.id = %s ORDER BY cp.id LIMIT 1", (case_id,)).fetchone()[0]
        twiml = (f'<Response><Connect><Stream url="wss://{self.host}/ws">'
                 f'<Parameter name="attempt_id" value="{attempt_id}"/></Stream></Connect></Response>')
        # Recorded from the start, each side on its own channel (the opening line says the call is recorded).
        call = self.client.calls.create(to=phone, from_=self.from_number, twiml=twiml, timeout=RING_SECS,
                                        time_limit=MAX_CALL_SECS, record=True, recording_channels="dual")
        with conn.transaction():
            conn.execute("UPDATE attempt SET provider_call_id = %s, recording_key = %s WHERE id = %s",
                         (call.sid, f"twilio:{call.sid}", attempt_id))
        self.wait_for_end(conn, attempt_id, call.sid, heartbeat)

    def lookup(self, conn, attempt_id, heartbeat=lambda: None):
        """A retried dial: follow the call we already placed instead of placing another.
        None if the SID was never saved (a crash between Twilio accepting the call and our write)."""
        sid = conn.execute("SELECT provider_call_id FROM attempt WHERE id = %s", (attempt_id,)).fetchone()[0]
        if sid is None:
            return None
        return self.wait_for_end(conn, attempt_id, sid, heartbeat)

    def wait_for_end(self, conn, attempt_id, sid, heartbeat):
        started, completed_at, n = time.monotonic(), None, 0
        while time.monotonic() - started < RING_SECS + MAX_CALL_SECS + BOT_REPORT_SECS:  # 14:30, under 15:00
            heartbeat()
            status, outcome = conn.execute("SELECT status, outcome FROM attempt WHERE id = %s",
                                           (attempt_id,)).fetchone()
            if status == "ENDED":  # the voice bot wrote how the call went
                return outcome
            if n % STATUS_EVERY == 0:
                twilio_status = self.client.calls(sid).fetch().status
                if twilio_status in NOT_CONNECTED:
                    finish_attempt(conn, attempt_id, NOT_CONNECTED[twilio_status], only_if_open=True)
                    return NOT_CONNECTED[twilio_status]
                if twilio_status == "completed" and completed_at is None:
                    completed_at = time.monotonic()
            grace = BOT_REPORT_SECS if status == "IN_CALL" else BOT_GRACE_SECS
            if completed_at and time.monotonic() - completed_at > grace:
                finish_attempt(conn, attempt_id, "DROPPED", only_if_open=True)  # bot never reported
                return "DROPPED"
            n += 1
            time.sleep(POLL_SECS)
        finish_attempt(conn, attempt_id, "CALL_FAILED", only_if_open=True)
        return "CALL_FAILED"


def delete_old_recordings(client, conn, now):
    """Deletes Twilio recordings past retention and clears their keys. Returns how many calls were cleared."""
    rows = conn.execute("SELECT id, provider_call_id FROM attempt WHERE recording_key LIKE 'twilio:%%' "
                        "AND started_at < %s", (now - RECORDING_RETENTION,)).fetchall()
    for attempt_id, sid in rows:
        for recording in client.recordings.list(call_sid=sid):
            recording.delete()
        with conn.transaction():
            conn.execute("UPDATE attempt SET recording_key = NULL WHERE id = %s", (attempt_id,))
    return len(rows)
