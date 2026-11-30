-- 062: a panel login may make a NEW credential (AG-90).
--
-- A row has one target: `credential_id` (a re-login of that credential) or `scope` + `label`
-- (a new credential, made by the worker after the login succeeds). `mode` says how: an
-- interactive OAuth login, or an API key that `web` puts encrypted into `code_box`.
-- `priority` is the priority of the new credential. `conflict_credential_id` is a credential
-- on the same account, found at the save. It has no FK: an FK write would lock a second
-- credential row.
ALTER TABLE credential_login
    MODIFY credential_id BIGINT UNSIGNED NULL,
    ADD COLUMN mode     ENUM('interactive_oauth','api_key') NOT NULL DEFAULT 'interactive_oauth' AFTER credential_id,
    ADD COLUMN scope    VARCHAR(64)  NULL AFTER mode,
    ADD COLUMN label    VARCHAR(100) NULL AFTER scope,
    ADD COLUMN priority INT          NULL AFTER label,
    ADD COLUMN conflict_credential_id BIGINT UNSIGNED NULL,
    ADD KEY idx_credential_login_new (scope, label, status),
    ADD CONSTRAINT chk_credential_login_target
        CHECK ((credential_id IS NULL) = (scope IS NOT NULL) AND (scope IS NULL) = (label IS NULL));
