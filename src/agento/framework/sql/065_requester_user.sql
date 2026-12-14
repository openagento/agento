-- 065: link each job to the panel user who asked for it (framework/access/identity.py).
-- user_identity: an admin maps an external requester key to a user (byte-exact key).
-- identity_relink: the durable queue of relinks an identity writer still owes (cron `identity_relink`).
-- job.requester_user_id has no FK: user ids are never reused, so a deleted id grants nothing.
CREATE TABLE IF NOT EXISTS user_identity (
    id INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    user_id INT UNSIGNED NOT NULL,
    requester_key VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_user_identity_key (requester_key),
    KEY idx_user_identity_user (user_id),
    CONSTRAINT fk_user_identity_user FOREIGN KEY (user_id) REFERENCES `user` (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS identity_relink (
    id INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    `keys` JSON NOT NULL,
    emails JSON NOT NULL,
    linked_to INT UNSIGNED NULL,
    value_no INT UNSIGNED NOT NULL DEFAULT 0,
    last_job_id BIGINT UNSIGNED NOT NULL DEFAULT 0,
    next_try_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_identity_relink_due (next_try_at, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
-- job.requester_key / requester_email become byte-exact, so an index range of one value holds that value
-- only: a relink's locking read never locks or waits on a near match ("ïa" for "ia") (SEC-7, SCL-1).
ALTER TABLE job
    MODIFY requester_key   VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NULL,
    MODIFY requester_email VARCHAR(320) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NULL,
    ADD COLUMN requester_user_id INT UNSIGNED NULL AFTER requester_meta,
    ADD INDEX idx_job_requester_user (requester_user_id, id);
