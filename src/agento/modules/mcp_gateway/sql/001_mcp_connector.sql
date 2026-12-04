-- 001: connectors (modules/mcp_gateway). One row per remote MCP server. The declaration of each
-- discovered tool is a framework `module_tool` row (framework/sql/064_module_tool.sql); the master
-- switch of a connector is the `module_tool` row named like its identifier.
CREATE TABLE IF NOT EXISTS mcp_connector (
    id INT AUTO_INCREMENT PRIMARY KEY,
    -- [a-z][a-z0-9_]{1,15}, no "__", never changed after create
    identifier VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    name VARCHAR(100) NOT NULL,
    url VARCHAR(2048) NOT NULL,
    auth_type ENUM('none', 'bearer', 'headers') NOT NULL,
    -- config_revision of the last successful sync; NULL after a URL or auth change
    synced_revision INT NULL,
    -- +1 in every URL / auth / header write; it fences a sync and the clients
    config_revision INT NOT NULL DEFAULT 1,
    public_headers JSON NOT NULL,
    -- aes256s: JSON {name: value}; a bearer token is the Authorization header. Only the toolbox decrypts it.
    secret_headers TEXT NULL,
    status ENUM('pending', 'connecting', 'connected', 'degraded', 'error') NOT NULL DEFAULT 'pending',
    server_info JSON NULL,
    protocol_version VARCHAR(32) NULL,
    last_connected_at DATETIME NULL,
    last_synced_at DATETIME NULL,
    last_error VARCHAR(500) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_mcp_connector_identifier (identifier)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- What a sync knows about one discovered tool, beside its `module_tool` row.
CREATE TABLE IF NOT EXISTS mcp_connector_tool (
    module_tool_id INT PRIMARY KEY,
    connector_id INT NOT NULL,
    -- the exact upstream name, compared byte by byte: NO PAD, so `a` and `a ` are two names
    remote_name VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NOT NULL,
    title VARCHAR(255) NULL,
    output_schema JSON NULL,
    annotations JSON NULL,
    -- set when `annotations` changed after the first discovery: a warning, not a review
    annotations_changed_at DATETIME NULL,
    first_seen_at DATETIME NOT NULL,
    last_seen_at DATETIME NOT NULL,
    UNIQUE KEY uq_connector_remote (connector_id, remote_name),
    CONSTRAINT fk_mcp_connector_tool_tool FOREIGN KEY (module_tool_id) REFERENCES module_tool(id) ON DELETE CASCADE,
    CONSTRAINT fk_mcp_connector_tool_connector FOREIGN KEY (connector_id) REFERENCES mcp_connector(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
