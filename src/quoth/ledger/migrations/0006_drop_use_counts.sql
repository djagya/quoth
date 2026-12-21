-- One-way: the use counts (the core sorts by kind and id) and `scope` (always 'general') are gone.
ALTER TABLE claims DROP COLUMN use_count;
ALTER TABLE claims DROP COLUMN last_used_at;
ALTER TABLE claims DROP COLUMN scope;
