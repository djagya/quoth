-- The place of a value among the values of its instant (see ledger/core.py `_place`).
ALTER TABLE claims ADD COLUMN day_place INTEGER;
