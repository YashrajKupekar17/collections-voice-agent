-- Failed identity checks per call, so failures add up across calls (a lockout can't be dodged by redialling).
ALTER TABLE attempt ADD COLUMN verify_failures int NOT NULL DEFAULT 0;
