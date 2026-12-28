-- Forked sessions repeat their whole history. This finds the first copy of a message.
CREATE INDEX IF NOT EXISTS archive_events_message_text_idx
ON archive_events (replica_id, md5(payload->>'content'), local_sequence)
WHERE payload->>'kind' IN ('user', 'assistant');
