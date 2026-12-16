-- Append-only sanitized events, grouped by node and provision transition.
-- Existing site roles use the MariaDB Unix socket. No Ironic tables change.
CREATE TABLE IF NOT EXISTS skyline_ops.deployment_events (
    seq BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    node BINARY(16) NOT NULL,
    at_ms BIGINT UNSIGNED NOT NULL,
    anchor TINYINT UNSIGNED NOT NULL,
    event_id BINARY(32) NOT NULL,
    fact JSON NOT NULL,
    PRIMARY KEY (seq),
    UNIQUE KEY uniq_event (node, event_id),
    INDEX attempts (node, anchor, at_ms),
    INDEX timeline (node, at_ms, seq)
) ENGINE=InnoDB;
GRANT INSERT ON skyline_ops.deployment_events TO 'skyline-power'@'localhost';
GRANT SELECT ON skyline_ops.deployment_events TO 'os-web-baremetal'@'localhost';
