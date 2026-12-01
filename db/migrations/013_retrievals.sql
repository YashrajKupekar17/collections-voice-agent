-- Which policy clauses the agent was given on each turn, under which corpus version. A complaint ("your agent
-- said foreclosure is free") can be checked against the exact wording the agent saw that day.
ALTER TABLE attempt ADD COLUMN retrievals jsonb;
