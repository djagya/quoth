-- One-way: when an accepted value ended, and what came after it, are read from its subject (ledger/core.py
-- `timeline`), never stored. What stays: `valid_to` of a claim the owner forgot, `superseded_by` of a proposal another
-- one expired.
-- In a ledger 0.19 left, no value has its place yet: mark the ones that stood, which `_upgrade` files last.
UPDATE claims SET day_place = 1
WHERE day_place IS NULL AND review_status = 'accepted' AND valid_to IS NULL AND superseded_by IS NULL;
UPDATE claims SET valid_to = CASE WHEN review_status = 'accepted' AND (forget_reason IS NOT NULL OR superseded_by IS NULL)
                                  THEN valid_to END,
                  superseded_by = NULL, superseded_at = NULL
WHERE review_status IN ('accepted', 'rejected');
DROP INDEX IF EXISTS claims_superseded_by;
