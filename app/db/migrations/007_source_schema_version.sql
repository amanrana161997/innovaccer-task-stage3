-- Existing rows all came from v1 files.
ALTER TABLE source_records
    ADD COLUMN schema_version text NOT NULL DEFAULT 'v1' CHECK (schema_version IN ('v1', 'v2'));
