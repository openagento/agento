-- Agento: consolidated fresh-install schema
-- Equivalent to applying migrations 001 through 028 on a blank database.
-- This file is used ONLY for docker-entrypoint-initdb.d (fresh MySQL init).
-- Incremental upgrades are handled by setup:upgrade using individual migration files.

-- Migration tracking (must exist before anything else)
CREATE TABLE IF NOT EXISTS schema_migration (
    version     VARCHAR(255) NOT NULL PRIMARY KEY,
    applied_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    module      VARCHAR(255) NOT NULL DEFAULT 'framework'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Workspace & Agent View hierarchy
CREATE TABLE IF NOT EXISTS workspace (
    id          INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    code        VARCHAR(50)  NOT NULL,
    label       VARCHAR(255) NOT NULL DEFAULT '',
    is_active   TINYINT(1)   NOT NULL DEFAULT 1,
    created_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uk_workspace_code (code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS agent_view (
    id            INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    workspace_id  INT UNSIGNED NOT NULL,
    code          VARCHAR(50)  NOT NULL,
    label         VARCHAR(255) NOT NULL DEFAULT '',
    is_active     TINYINT(1)   NOT NULL DEFAULT 1,
    created_at    TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at    TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uk_agent_view_code (code),
    KEY idx_agent_view_workspace (workspace_id),
    CONSTRAINT fk_agent_view_workspace
        FOREIGN KEY (workspace_id) REFERENCES workspace(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Schedule (056: the generic table of every schedule source, docs/architecture/schedules.md)
CREATE TABLE IF NOT EXISTS schedule (
    id                  BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    source_ref          VARCHAR(255) NULL,
    agent_view_id       INT UNSIGNED NULL,
    title               VARCHAR(500) NOT NULL DEFAULT '',
    source              VARCHAR(32)  NOT NULL DEFAULT 'scheduler',
    cron_expr           VARCHAR(100) NULL,
    enabled             BOOLEAN NOT NULL DEFAULT TRUE,
    created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    owner_user_id       INT UNSIGNED NULL,
    owner_agent_view_id INT UNSIGNED NULL,
    prompt              MEDIUMTEXT NULL,
    attachments         TEXT NULL,
    rrule               VARCHAR(1024) NULL,
    starts_at           DATETIME NULL,
    timezone            VARCHAR(64) NULL,
    harness             VARCHAR(64) NULL,
    model               VARCHAR(128) NULL,
    next_fire_at        DATETIME NULL,
    last_fire_at        DATETIME NULL,
    anchor_local        DATETIME NULL,
    last_error          VARCHAR(255) NULL,
    deleted_at          DATETIME NULL,
    created_job_id      BIGINT UNSIGNED NULL,
    UNIQUE KEY uq_schedule_agent_view_issue (agent_view_id, source_ref),
    KEY idx_schedule_agent_view (agent_view_id),
    KEY idx_schedule_due (enabled, next_fire_at),
    KEY idx_schedule_deleted (deleted_at),
    KEY idx_schedule_owner_user (owner_user_id),
    KEY idx_schedule_owner_view (owner_agent_view_id),
    CONSTRAINT fk_schedule_agent_view
        FOREIGN KEY (agent_view_id) REFERENCES agent_view(id) ON DELETE SET NULL,
    CONSTRAINT fk_schedule_owner_view
        FOREIGN KEY (owner_agent_view_id) REFERENCES agent_view(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Thread (054): the jobs of one conversation of work; `key` names its directory.
CREATE TABLE IF NOT EXISTS thread (
    id              BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    agent_view_id   INT UNSIGNED NULL,
    ref             VARCHAR(600) NOT NULL,
    ref_hash        CHAR(40) NOT NULL,
    `key`           CHAR(32) NOT NULL,
    created_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_thread_ref (agent_view_id, ref_hash),
    UNIQUE KEY uq_thread_key (`key`),
    CONSTRAINT fk_thread_agent_view FOREIGN KEY (agent_view_id) REFERENCES agent_view(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Job
CREATE TABLE IF NOT EXISTS job (
    id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    schedule_id     BIGINT UNSIGNED NULL,
    parent_job_id   BIGINT UNSIGNED NULL,
    depth           TINYINT UNSIGNED NOT NULL DEFAULT 0,
    thread_id       BIGINT UNSIGNED NULL,
    resume_job_id   BIGINT UNSIGNED NULL,
    line_id         BIGINT UNSIGNED NULL,
    type            VARCHAR(32)  NOT NULL,   -- open vocabulary (PRD E3-E5 §4.2)
    source          VARCHAR(50) NOT NULL DEFAULT 'jira',
    agent_view_id   INT UNSIGNED NULL,
    priority        TINYINT UNSIGNED NOT NULL DEFAULT 50,
    reference_id    VARCHAR(512) NULL,
    agent_type      VARCHAR(64) NULL,          -- harness id (pre-0.15 name kept)
    provider        VARCHAR(64) NULL,          -- model/API vendor for this run
    model           VARCHAR(50) NULL,
    input_tokens    BIGINT UNSIGNED NULL,
    output_tokens   BIGINT UNSIGNED NULL,
    prompt          MEDIUMTEXT NULL,
    output          MEDIUMTEXT NULL,
    context         TEXT NULL,
    attachments     TEXT NULL,
    idempotency_key VARCHAR(512) NOT NULL,
    requester_key   VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NULL,  -- 065: byte-exact
    requester_email VARCHAR(320) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NULL,  -- 065: byte-exact
    requester_trust VARCHAR(32) NOT NULL DEFAULT 'claimed',
    requester_meta  JSON NULL,
    requester_user_id INT UNSIGNED NULL,  -- 065, no FK: user ids are never reused
    status          ENUM('TODO', 'RUNNING', 'SUCCESS', 'FAILED', 'DEAD', 'PAUSED') NOT NULL DEFAULT 'TODO',
    attempt         TINYINT UNSIGNED NOT NULL DEFAULT 0,
    max_attempts    TINYINT UNSIGNED NOT NULL DEFAULT 3,
    scheduled_after TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at      TIMESTAMP NULL,
    finished_at     TIMESTAMP(6) NULL,
    result_summary  TEXT NULL,
    error_message   TEXT NULL,
    error_class     VARCHAR(100) NULL,
    pid             INT DEFAULT NULL,
    runner_ref      VARCHAR(128) DEFAULT NULL,
    session_id      VARCHAR(255) DEFAULT NULL,
    toolbox_mcp_calls INT DEFAULT NULL,
    toolbox_mcp_connected BOOLEAN DEFAULT NULL,
    created_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    test_config     JSON NULL,

    UNIQUE KEY uq_job_idempotency (idempotency_key),
    KEY idx_job_dequeue (status, scheduled_after),
    KEY idx_job_auth_wait (status, error_class, id),
    KEY idx_job_schedule (schedule_id),
    KEY idx_job_parent (parent_job_id),
    KEY idx_job_thread (thread_id, depth, status),
    KEY idx_job_thread_turn (thread_id, depth, finished_at),
    KEY idx_job_resume (resume_job_id),
    KEY idx_job_line (line_id, status),
    KEY idx_job_agent_view (agent_view_id),
    KEY idx_job_priority_created (priority DESC, created_at ASC),
    KEY idx_job_requester_key (requester_key),
    KEY idx_job_requester_email (requester_email),
    KEY idx_job_requester_user (requester_user_id, id),  -- 065
    KEY idx_job_search (type, status, agent_view_id, reference_id, id),  -- 059

    CONSTRAINT fk_job_schedule
        FOREIGN KEY (schedule_id) REFERENCES schedule(id) ON DELETE SET NULL,
    CONSTRAINT fk_job_agent_view
        FOREIGN KEY (agent_view_id) REFERENCES agent_view(id) ON DELETE SET NULL,
    CONSTRAINT fk_job_parent FOREIGN KEY (parent_job_id) REFERENCES job(id) ON DELETE SET NULL,
    CONSTRAINT fk_job_thread FOREIGN KEY (thread_id) REFERENCES thread(id) ON DELETE SET NULL,
    CONSTRAINT fk_job_resume FOREIGN KEY (resume_job_id) REFERENCES job(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Credential registry (credentials stored encrypted inline; see framework/crypto.py).
-- Credentials form a per-scope pool; selection is LRU over healthy (status='ok') rows.
-- `scope` is the open credential scope a harness declares in di.json (e.g. "claude");
-- `agent_type` is the pre-0.15 column, kept NOT NULL and dual-written for one cycle
-- (dropped next release — see ROADMAP.md). Must stay byte-identical to the state
-- produced by 030_credential_scope_and_rename.sql on an upgraded database.
CREATE TABLE IF NOT EXISTS credential (
    id               BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    agent_type       VARCHAR(64)  NOT NULL,
    scope            VARCHAR(64)  NOT NULL,
    type             VARCHAR(32)  NOT NULL DEFAULT 'oauth',
    label            VARCHAR(100) NOT NULL,
    credentials      MEDIUMTEXT   NULL,
    token_limit      BIGINT UNSIGNED NOT NULL DEFAULT 0,
    enabled          BOOLEAN NOT NULL DEFAULT TRUE,
    status           ENUM('ok','error') NOT NULL DEFAULT 'ok',
    priority         INT          NOT NULL DEFAULT 0,
    error_msg        TEXT         NULL,
    error_source     ENUM('auto','operator') NULL DEFAULT NULL,
    expires_at       DATETIME     NULL,
    throttled_until  DATETIME     NULL,
    lease_owner      VARCHAR(64)  NULL DEFAULT NULL,
    leased_until     DATETIME     NULL DEFAULT NULL,
    used_at          DATETIME(6)  NULL,
    limits           JSON         NULL,
    limits_at        DATETIME     NULL,
    created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    -- Per SCOPE, not global: a label only means anything inside its scope, and the
    -- same label in two scopes is two distinct credentials (see migration 032).
    UNIQUE KEY uq_credential_scope_label (scope, label),
    KEY idx_credential_scope_enabled (scope, enabled),
    KEY idx_credential_pool_select (scope, enabled, status, priority, used_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Usage tracking. credential_id is NULLABLE: a provider that requires no credential
-- still produces usage, attributed by (harness, provider) instead.
CREATE TABLE IF NOT EXISTS usage_log (
    id               BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    credential_id    BIGINT UNSIGNED NULL,
    harness          VARCHAR(64)  NULL,
    provider         VARCHAR(64)  NULL,
    tokens_used      BIGINT UNSIGNED NOT NULL DEFAULT 0,
    input_tokens     BIGINT UNSIGNED NOT NULL DEFAULT 0,
    output_tokens    BIGINT UNSIGNED NOT NULL DEFAULT 0,
    model            VARCHAR(50)  NULL,
    reference_id     VARCHAR(255) NULL,
    duration_ms      INT UNSIGNED NOT NULL DEFAULT 0,
    created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_usage_credential_time (credential_id, created_at),
    CONSTRAINT fk_usage_credential FOREIGN KEY (credential_id) REFERENCES credential(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Scoped configuration (Magento-style)
CREATE TABLE IF NOT EXISTS core_config_data (
    config_id  INT AUTO_INCREMENT PRIMARY KEY,
    scope      VARCHAR(16)  NOT NULL DEFAULT 'default',
    scope_id   INT          NOT NULL DEFAULT 0,
    path       VARCHAR(255) NOT NULL,
    value      TEXT         NULL,
    encrypted  TINYINT(1)   NOT NULL DEFAULT 0,
    updated_at TIMESTAMP    DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uk_scope_path (scope, scope_id, path)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Data patch tracking
CREATE TABLE IF NOT EXISTS data_patch (
    name        VARCHAR(255) NOT NULL,
    module      VARCHAR(255) NOT NULL,
    applied_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (module, name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Ingress identity routing
CREATE TABLE IF NOT EXISTS ingress_identity (
    id              INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    identity_type   VARCHAR(32)  NOT NULL,
    identity_value  VARCHAR(255) NOT NULL,
    agent_view_id   INT UNSIGNED NOT NULL,
    priority        INT          NOT NULL DEFAULT 0,
    is_active       TINYINT(1)   NOT NULL DEFAULT 1,
    created_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uk_ingress_type_value (identity_type, identity_value),
    KEY idx_ingress_agent_view (agent_view_id),
    KEY idx_ingress_type_active_priority (identity_type, is_active, priority),
    CONSTRAINT fk_ingress_agent_view
        FOREIGN KEY (agent_view_id) REFERENCES agent_view(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Toolbox capability tokens (hashes only — the raw token is never stored).
CREATE TABLE toolbox_capability (
    id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    token_hash    CHAR(64)        NOT NULL,
    kind          VARCHAR(32)     NOT NULL,
    agent_view_id INT UNSIGNED    NULL,
    job_id        BIGINT UNSIGNED NULL,
    expires_at    DATETIME        NOT NULL,
    revoked_at    DATETIME        NULL,
    created_at    DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
    actor              VARCHAR(16)     NULL,
    subject_id         VARCHAR(128)    NULL,
    on_behalf_of       VARCHAR(128)    NULL,
    workspace_id       INT UNSIGNED    NULL,
    execution_id       VARCHAR(64)     NULL,
    app_artifact_code  VARCHAR(64)     NULL,
    app_version_id     VARCHAR(64)     NULL,
    app_launch_id      VARCHAR(64)     NULL,
    tool_ceiling       JSON            NULL,
    allowed_transports JSON            NULL,
    source_kind        VARCHAR(32)     NULL,
    source_id          VARCHAR(64)     NULL,
    consumed_at        DATETIME        NULL,
    test_config        JSON            NULL,
    UNIQUE KEY uk_toolbox_capability_hash (token_hash),
    KEY idx_toolbox_capability_job (job_id),
    KEY idx_toolbox_capability_expires (expires_at),
    KEY idx_toolbox_capability_source (source_kind, source_id),
    -- A deleted agent_view takes its live capabilities with it, so a token can never
    -- outlive the scope it names and land on the strict resolver's error path instead.
    CONSTRAINT fk_toolbox_capability_view FOREIGN KEY (agent_view_id)
        REFERENCES agent_view (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE tool_invocation (
    id                BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    execution_id      CHAR(36)        NOT NULL,
    -- 047: the RUN's execution id (§6.4.2). Not `execution_id` above, which is a fresh
    -- per-call UUID and is UNIQUE.
    run_execution_id  VARCHAR(64)     NULL,
    -- The capability by id, never its value. No FK: expired capabilities are purged,
    -- and the audit record outlives them.
    capability_id     BIGINT UNSIGNED NULL,
    transport         VARCHAR(8)      NOT NULL,
    actor             VARCHAR(16)     NULL,
    subject_id        VARCHAR(128)    NULL,
    on_behalf_of      VARCHAR(128)    NULL,
    tool_name         VARCHAR(128)    NOT NULL,
    -- SHA-256 of the canonical JSON arguments, never the values.
    args_sha256       CHAR(64)        NOT NULL,
    agent_view_id     INT UNSIGNED    NULL,
    workspace_id      INT UNSIGNED    NULL,
    app_artifact_code VARCHAR(64)     NULL,
    app_version_id    VARCHAR(64)     NULL,
    app_launch_id     VARCHAR(64)     NULL,
    -- pending until the dispatcher finalizes it; a row left pending is itself a signal.
    outcome           VARCHAR(24)     NOT NULL,
    created_at        DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
    -- 047: the projection's checkpoint, on the producer row (§6.4.2).
    conversation_relayed_at DATETIME  NULL,
    -- 055: 1 when the test-run stub answered the call and the handler did not run.
    stubbed           TINYINT(1)      NOT NULL DEFAULT 0,
    UNIQUE KEY uk_tool_invocation_execution (execution_id),
    KEY idx_tool_invocation_capability (capability_id),
    KEY idx_tool_invocation_created (created_at),
    KEY idx_tool_invocation_conversation_relay (conversation_relayed_at, id),
    KEY idx_tool_invocation_run_execution (run_execution_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Roles are rows (050_role). `admin` and `user` are seeded; `admin` holds every admin panel
-- operation built in (accounts.held_admin), another role holds the ones granted to it.
CREATE TABLE IF NOT EXISTS role (
    code       VARCHAR(16) NOT NULL PRIMARY KEY,
    label      VARCHAR(64) NOT NULL,
    created_at DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_role_label (label)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

INSERT IGNORE INTO role (code, label) VALUES ('admin', 'Administrator'), ('user', 'User');

-- Platform users (E1.5, PRD E2 §5). Login and RBAC logic are E2's.
-- `user` is a non-reserved keyword in MySQL 8: always backtick it.
CREATE TABLE IF NOT EXISTS `user` (
    id            INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    username      VARCHAR(191) NOT NULL,
    -- NULL until a password is set: such a user cannot log in with one.
    password_hash VARCHAR(255) NULL,
    -- No default: every user is given a role on purpose.
    role          VARCHAR(16)  NOT NULL,
    ui_locale     VARCHAR(35)  NULL,
    -- Set only by an invitation (063): the provenance of a pending account.
    invited_at    DATETIME     NULL,
    is_active     TINYINT(1)   NOT NULL DEFAULT 1,
    created_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uk_user_username (username),
    CONSTRAINT fk_user_role FOREIGN KEY (role) REFERENCES role (code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 056: declared here because `user` is created after `schedule`.
ALTER TABLE schedule ADD CONSTRAINT fk_schedule_owner_user
    FOREIGN KEY (owner_user_id) REFERENCES `user`(id) ON DELETE CASCADE;

-- One-time tokens of a password reset and an invitation (063). Hashes only.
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

-- 065: an admin maps an external requester key to a user (framework/access/identity.py).
CREATE TABLE IF NOT EXISTS user_identity (
    id INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    user_id INT UNSIGNED NOT NULL,
    requester_key VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_user_identity_key (requester_key),
    KEY idx_user_identity_user (user_id),
    CONSTRAINT fk_user_identity_user FOREIGN KEY (user_id) REFERENCES `user` (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 065: the relinks an identity writer still owes (cron `identity_relink`).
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

-- Panel sessions behind the __Host- cookie (E1.5, PRD E2 §4.2). Hashes only.
CREATE TABLE IF NOT EXISTS session (
    id          VARCHAR(64)  NOT NULL PRIMARY KEY,
    token_hash  CHAR(64)     NOT NULL,
    user_id     INT UNSIGNED NOT NULL,
    created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at  DATETIME     NOT NULL,
    revoked_at  DATETIME     NULL,
    UNIQUE KEY uk_session_token_hash (token_hash),
    KEY idx_session_user (user_id),
    KEY idx_session_expires (expires_at),
    CONSTRAINT fk_session_user FOREIGN KEY (user_id)
        REFERENCES `user` (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Miniapp launches (E1.5, PRD E2 §4.3 and PRD E6 §5). Hashes only.
-- artifact_code and version_id have no FK: versioned artifacts live in the store, not in MySQL.
-- version_id is a VA version id string (v-YYYYMMDD-HHMMSS-xxxx), pinned at launch.
CREATE TABLE IF NOT EXISTS launch (
    id                   VARCHAR(64)  NOT NULL PRIMARY KEY,
    token_hash           CHAR(64)     NOT NULL,
    user_id              INT UNSIGNED NOT NULL,
    artifact_code        VARCHAR(64)  NOT NULL,
    version_id           VARCHAR(64)  NOT NULL,
    manifest_fingerprint CHAR(64)     NOT NULL,
    allowed_actions      JSON         NOT NULL,
    -- The server-side integration config scope the launch pins.
    workspace_id         INT UNSIGNED NOT NULL,
    agent_view_id        INT UNSIGNED NULL,
    created_at           DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at           DATETIME     NOT NULL,
    revoked_at           DATETIME     NULL,
    -- The one-time exchange code of PRD E2 §4.3 (query parameter `code`).
    exchange_code_hash   CHAR(64)     NULL,
    exchange_expires_at  DATETIME     NULL,
    exchange_redeemed_at DATETIME     NULL,
    UNIQUE KEY uk_launch_token_hash (token_hash),
    UNIQUE KEY uk_launch_exchange_code_hash (exchange_code_hash),
    KEY idx_launch_user (user_id),
    KEY idx_launch_expires (expires_at),
    CONSTRAINT fk_launch_user FOREIGN KEY (user_id)
        REFERENCES `user` (id) ON DELETE CASCADE,
    CONSTRAINT fk_launch_workspace FOREIGN KEY (workspace_id)
        REFERENCES workspace (id) ON DELETE CASCADE,
    CONSTRAINT fk_launch_agent_view FOREIGN KEY (agent_view_id)
        REFERENCES agent_view (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Role grants (E1.5, PRD E2 §5.1): a role may use a toolbox tool or a platform operation.
-- Exactly one of workspace_id / agent_view_id should be set, or neither for an admin
-- panel leaf (acl.json screens). MySQL 8.0 refuses a CHECK on a column with an FK
-- referential action (ER 3823), so the rule is the writers' (accounts._check_grant); the scoped
-- readers treat a row with both or neither as no grant.
CREATE TABLE IF NOT EXISTS role_grant (
    id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    role          VARCHAR(16)  NOT NULL,
    grant_kind    VARCHAR(16)  NOT NULL,
    name          VARCHAR(128) NOT NULL,
    workspace_id  INT UNSIGNED NULL,
    agent_view_id INT UNSIGNED NULL,
    created_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_role_grant_lookup (role, grant_kind, name),
    CONSTRAINT chk_role_grant_kind CHECK (grant_kind IN ('tool', 'operation')),
    CONSTRAINT fk_role_grant_role FOREIGN KEY (role)
        REFERENCES role (code) ON DELETE CASCADE,
    CONSTRAINT fk_role_grant_workspace FOREIGN KEY (workspace_id)
        REFERENCES workspace (id) ON DELETE CASCADE,
    CONSTRAINT fk_role_grant_agent_view FOREIGN KEY (agent_view_id)
        REFERENCES agent_view (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- PRD E3-E5 §7.5 — the request limiter's counters. DB-backed, because an in-process
-- counter limits one replica each and the panel may run several.
-- No FK: a bucket key is a hash, and a bucket must outlive whatever it was derived from.
CREATE TABLE IF NOT EXISTS limit_bucket (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    bucket_key CHAR(64) NOT NULL,             -- always sha256 hex, never the credential
    bucket_kind VARCHAR(16) NOT NULL,         -- user | session | launch | address | fallback
    window_start DATETIME NOT NULL,
    request_count INT UNSIGNED NOT NULL DEFAULT 0,
    auth_failures INT UNSIGNED NOT NULL DEFAULT 0,
    held_until DATETIME NULL,
    -- max(window_end, held_until) + core/limits/bucket_retention_seconds: the retention is
    -- a floor on the sweep interval, never a cap on a live row's life.
    expires_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_bucket (bucket_kind, bucket_key),
    KEY idx_expires_at (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- PRD E3-E5 §6.4.1 — the framework's transactional outbox.
-- A row is written through the CALLER's cursor, so it commits with the transition it
-- describes: either both are there or neither is.
-- No FK on job_id: jobs are pruned on their own schedule, and §6.4.1 specifies what a
-- relay does when the job is gone.
-- No conversation_id: the framework does not know about conversations. The relay resolves
-- one, which is what keeps this table module-agnostic (PLC-2).
CREATE TABLE IF NOT EXISTS job_event_outbox (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    job_id BIGINT UNSIGNED NOT NULL,
    execution_id VARCHAR(64) NULL,
    kind VARCHAR(32) NOT NULL,
    payload JSON NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    relayed_at DATETIME NULL,
    PRIMARY KEY (id),
    KEY idx_relayed_id (relayed_at, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 046: one row per unbroken run of deferrals on one job (PRD E3-E5 §4.4, §10.1).
--
-- A conversation blocked behind its own earlier turn is offered and deferred once per poll
-- tick. Announcing every deferral would put hundreds of identical events in a thread; the
-- stretch collapses them into one, announced when the stretch CLOSES with the final count.
-- `closed_at IS NULL` means "still blocked", which is why the prune never touches such a row.
CREATE TABLE IF NOT EXISTS job_defer_stretch (
    id          BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    job_id      BIGINT UNSIGNED NOT NULL,   -- no FK: jobs are pruned on their own schedule
    stretch_seq INT UNSIGNED NOT NULL,
    defer_count INT UNSIGNED NOT NULL DEFAULT 0,
    line_wait   TINYINT(1) NOT NULL DEFAULT 0,
    opened_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    closed_at   DATETIME NULL,
    UNIQUE KEY uq_job_stretch (job_id, stretch_seq),
    KEY idx_closed_id (closed_at, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- One panel re-login. `web` inserts it (`pending`); the cron worker `credential:web-login`
-- claims it and drives the vendor CLI. The pasted code is never stored in plain text:
-- `code_box` is the code encrypted with AGENTO_ENCRYPTION_KEY (crypto.py). It is cleared on
-- every terminal write. `code_key` is unused since D-BACKEND-1 (it held an RSA public key).
-- 062: a row targets `credential_id` (a re-login) or `scope` + `label` (a new credential, made
-- by the worker after the login). `conflict_credential_id` has no FK: an FK write would lock a
-- second credential row.
CREATE TABLE IF NOT EXISTS credential_login (
    id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    credential_id BIGINT UNSIGNED NULL,
    mode          ENUM('interactive_oauth','api_key') NOT NULL DEFAULT 'interactive_oauth',
    scope         VARCHAR(64)     NULL,
    label         VARCHAR(100)    NULL,
    priority      INT             NULL,
    status        ENUM('pending','starting','waiting','verifying','done','failed','cancelled') NOT NULL,
    verify_url    VARCHAR(2048)   NULL,
    user_code     VARCHAR(64)     NULL,
    needs_code    BOOLEAN         NOT NULL DEFAULT FALSE,
    code_key      TEXT            NULL,
    code_box      VARBINARY(1024) NULL,
    error_code    VARCHAR(32)     NULL,
    created_by    INT UNSIGNED    NULL,
    created_at    DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at    DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    heartbeat_at  DATETIME        NULL,
    expires_at    DATETIME        NOT NULL,
    conflict_credential_id BIGINT UNSIGNED NULL,
    KEY idx_credential_login_credential (credential_id, status),
    KEY idx_credential_login_new (scope, label, status),
    CONSTRAINT chk_credential_login_target
        CHECK ((credential_id IS NULL) = (scope IS NOT NULL) AND (scope IS NULL) = (label IS NULL)),
    CONSTRAINT fk_credential_login_credential FOREIGN KEY (credential_id)
        REFERENCES credential (id) ON DELETE CASCADE,
    CONSTRAINT fk_credential_login_user FOREIGN KEY (created_by)
        REFERENCES `user` (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 060: the tool catalog (framework/tool_catalog.py). One row per (source, tool name), synced from
-- the enabled module manifests by `tool:sync-catalog`. The sync never deletes a row: a tool gone
-- from every manifest is marked `present = 0`, so the admin's label overrides survive its return.
-- Effective labels = default_labels, plus the `add` rows, minus the `remove` rows.
-- A tool is reviewed while reviewed_hash equals contract_hash. A contract change bumps `revision`.
CREATE TABLE IF NOT EXISTS tool_catalog (
    id INT AUTO_INCREMENT PRIMARY KEY,
    source VARCHAR(128) NOT NULL,
    tool_name VARCHAR(191) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    alias VARCHAR(191) NOT NULL,
    toolset VARCHAR(128) NULL,
    description TEXT NULL,
    default_labels JSON NOT NULL,
    contract_hash CHAR(40) NOT NULL,
    reviewed_hash CHAR(40) NULL,
    revision INT NOT NULL DEFAULT 0,
    present TINYINT(1) NOT NULL DEFAULT 1,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_tool_source_name (source, tool_name),
    KEY idx_tool_alias (alias)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS tool_label (
    id INT AUTO_INCREMENT PRIMARY KEY,
    label_key VARCHAR(64) NOT NULL UNIQUE,
    name VARCHAR(100) NOT NULL,
    name_norm VARCHAR(100) NOT NULL UNIQUE,
    is_protected TINYINT(1) NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS tool_label_assignment (
    tool_id INT NOT NULL,
    label_id INT NOT NULL,
    mode ENUM('add','remove') NOT NULL,
    PRIMARY KEY (tool_id, label_id),
    CONSTRAINT fk_tla_tool FOREIGN KEY (tool_id) REFERENCES tool_catalog(id) ON DELETE CASCADE,
    CONSTRAINT fk_tla_label FOREIGN KEY (label_id) REFERENCES tool_label(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS module_tool (
    id INT AUTO_INCREMENT PRIMARY KEY,
    module VARCHAR(64) NOT NULL,
    tool_name VARCHAR(50) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    tool_key VARCHAR(50) CHARACTER SET ascii COLLATE ascii_bin
        GENERATED ALWAYS AS (REPLACE(REPLACE(LOWER(tool_name), '-', '_'), '/', '__')) STORED,
    toolset VARCHAR(128) NOT NULL,
    description TEXT NOT NULL,
    input_schema JSON NOT NULL,
    requires VARCHAR(50) NULL,
    default_labels JSON NOT NULL,
    present TINYINT(1) NOT NULL DEFAULT 1,
    contract_hash CHAR(40) NOT NULL,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_module_tool_name (tool_name),
    KEY ix_module_tool_key (tool_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

INSERT IGNORE INTO tool_label (label_key, name, name_norm, is_protected) VALUES
    ('private-data', 'Private data access', 'private data access', 1),
    ('untrusted-content', 'Untrusted content', 'untrusted content', 1),
    ('external-communication', 'External communication', 'external communication', 1),
    ('stub-in-test', 'Stub in test', 'stub in test', 1);

-- Mark all framework migrations as applied so setup:upgrade skips them
INSERT INTO schema_migration (version) VALUES
    ('001_create_tables'),
    ('002_generalize_jobs'),
    ('003_rename_queued_to_todo'),
    ('004_add_followup_type'),
    ('005_agent_manager'),
    ('007_model_and_tracking'),
    ('008_job_prompt_output'),
    ('009_add_blank_type'),
    ('010_core_config_data'),
    ('011_module_migrations'),
    ('012_data_patches_table'),
    ('013_singular_table_names'),
    ('014_workspace_agent_view'),
    ('015_ingress_identity'),
    ('016_job_priority'),
    ('017_job_pid_session_tracking'),
    ('018_job_paused_status'),
    ('019_oauth_token_inline_credentials'),
    ('020_oauth_token_pool'),
    ('021_job_toolbox_mcp_calls'),
    ('022_oauth_token_type_priority'),
    ('023_drop_oauth_token_model'),
    ('024_oauth_token_used_at_precision'),
    ('025_job_toolbox_mcp_connected'),
    ('026_job_requester'),
    ('027_widen_job_reference_keys'),
    ('028_oauth_token_throttled_until'),
    ('029_ingress_identity_priority'),
    -- 030 must be seeded too: this file already creates the post-030 schema, so without
    -- the marker the first setup:upgrade would try to RENAME a nonexistent oauth_token.
    ('030_credential_scope_and_rename'),
    ('031_job_provider'),
    ('032_credential_label_unique_per_scope'),
    ('033_drop_historical_credential_indexes'),
    ('034_credential_error_source_and_refresh_lease'),
    ('035_toolbox_capability'),
    ('036_toolbox_capability_auth_context'),
    ('037_tool_invocation'),
    ('038_user'),
    ('039_session'),
    ('040_launch'),
    ('041_role_grant'),
    ('042_app_version_id_varchar'),
    ('043_job_type_varchar'),
    ('044_limit_bucket'),
    ('045_job_event_outbox'),
    ('046_job_defer_stretch'),
    ('047_tool_invocation_run_execution'),
    ('048_credential_login'),
    ('049_tool_invocation_run_execution_index'),
    ('050_role'),
    ('051_job_runner_ref'),
    ('052_job_auth_wait_index'),
    ('053_job_parent_depth'),
    ('054_thread'),
    ('055_test_run'),
    ('056_generic_schedule'),
    ('057_job_attachments'),
    ('058_schedule_attachments'),
    ('059_job_search_index'),
    ('060_tool_catalog'),
    ('061_user_ui_locale'),
    ('062_credential_login_register'),
    ('063_account_management'),
    ('064_module_tool'),
    ('065_requester_user');
