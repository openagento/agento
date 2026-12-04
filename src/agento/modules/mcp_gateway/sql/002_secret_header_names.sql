-- 002: the NAMES of the secret headers, written with the encrypted value, so the panel can list them
-- without any Python code decrypting `secret_headers` (plan §7). Names only, never a value.
ALTER TABLE mcp_connector ADD COLUMN secret_header_names JSON NOT NULL DEFAULT (JSON_ARRAY()) AFTER secret_headers;
