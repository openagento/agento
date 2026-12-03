-- 063: one-time tokens for a password reset and an invitation, and the invite provenance.
--
-- `account_token` holds only the SHA-256 of a token (never the token). A token is single use:
-- `used_at` is set by the one UPDATE that redeems it. Delete of the user removes its tokens.
-- `user.invited_at` is set only by an invitation. A pending account (no password) is invited,
-- and resend, revoke and accept work only on such an account, so purge of old token rows
-- never loses the provenance.
CREATE TABLE IF NOT EXISTS account_token (
    id          INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    user_id     INT UNSIGNED NOT NULL,
    kind        ENUM('reset','invite') NOT NULL,
    token_hash  CHAR(64)     NOT NULL,
    expires_at  DATETIME     NOT NULL,
    used_at     DATETIME     NULL,
    created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_account_token_hash (token_hash),
    KEY idx_account_token_user (user_id),
    KEY idx_account_token_expires (expires_at),
    CONSTRAINT fk_account_token_user FOREIGN KEY (user_id)
        REFERENCES `user` (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

ALTER TABLE `user` ADD COLUMN invited_at DATETIME NULL AFTER ui_locale;
