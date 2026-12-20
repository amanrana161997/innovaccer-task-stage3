-- Set when v1 and v2 disagree about who a member ID belongs to. Held members are not called.
ALTER TABLE golden_records ADD COLUMN hold_reason text;

-- An open gap that the newest v2 record no longer lists.
ALTER TABLE member_gaps ADD COLUMN unconfirmed boolean NOT NULL DEFAULT false;
