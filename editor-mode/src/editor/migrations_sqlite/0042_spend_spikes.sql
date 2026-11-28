-- Alembic revision 0054: anomalous spending of a newsroom (spikes.py).
ALTER TABLE editor.tenants ADD COLUMN spend_paused_at text;
ALTER TABLE editor.tenants ADD COLUMN spend_told_at text;
ALTER TABLE editor.tenants ADD COLUMN spend_spike text;
ALTER TABLE editor.tenants ADD COLUMN spend_resumed_at text;
