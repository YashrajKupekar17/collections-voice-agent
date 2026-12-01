"""Who may open a media stream to the bot.

Twilio signs every request it makes, websockets included, with the account's auth token: X-Twilio-Signature
is an HMAC of the URL (and form parameters; a websocket has none). A request without a valid signature did
not come from our Twilio account, so the bot refuses it before saying a word (Twilio's Media Streams
security guidance).
"""

from twilio.request_validator import RequestValidator


def stream_url(headers, path, query=""):
    """The URL Twilio signed: the wss:// address in our TwiML, as seen through the tunnel or proxy."""
    return f"wss://{headers.get('host', '')}{path}" + (f"?{query}" if query else "")


def signed_by_twilio(headers, url, auth_token):
    signature = headers.get("x-twilio-signature")
    return bool(signature) and RequestValidator(auth_token).validate(url, {}, signature)
