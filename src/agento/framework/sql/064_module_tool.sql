-- 064: tools a module declares at runtime (framework/declared_tools.py). A module opts in with
-- `"dynamic_tools": true` in module.json and writes its own rows. `present = 0`: gone at its source.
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
