-- The telephony provider's ID for the call (Twilio Call SID), so a retried dial can look the call up.
ALTER TABLE attempt ADD COLUMN provider_call_id text;
