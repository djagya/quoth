-- Subjects follow `supersedes` links in both directions and the changed-claim checks look
-- up the claims that replaced one; without these a scan runs per row and every propose,
-- health and review digest slows with the ledger.
CREATE INDEX claims_supersedes ON claims(supersedes);
CREATE INDEX claims_superseded_by ON claims(superseded_by);
