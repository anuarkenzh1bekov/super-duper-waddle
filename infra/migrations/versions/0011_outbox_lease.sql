-- 0011_outbox_lease: files of deleted matches are removed outside of a transaction. A worker takes an item for a limited
-- time instead of holding its row; if the worker dies, the item is free again when the time is over.
alter table core.deletion_outbox
  add column lease_id uuid,
  add column leased_until timestamptz;
