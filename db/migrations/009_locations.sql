-- Where the borrower may be. The address gives borrower.timezone and the US state; a phone's area code can
-- point elsewhere. Reg F comment 6(b)(1)(i)-2: with conflicting location data, a call must be at a convenient
-- time in every known location.
ALTER TABLE borrower ADD COLUMN state text;          -- US state code, for state rules on top of Reg F
ALTER TABLE contact_point ADD COLUMN timezone text;  -- from the number's area code, if it differs
