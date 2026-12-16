USE skyline_ops;
-- Only a controlled import of identified, distinct boot journals may mark verified.
CREATE TABLE IF NOT EXISTS power_boot_journal (
    node BINARY(16) NOT NULL, event_id BINARY(32) NOT NULL,
    previous_boot BINARY(16) NOT NULL, current_boot BINARY(16) NOT NULL,
    shutdown_ms BIGINT UNSIGNED NULL, ssh_listen_ms BIGINT UNSIGNED NOT NULL,
    multi_user_ms BIGINT UNSIGNED NOT NULL,
    PRIMARY KEY (node,event_id), UNIQUE KEY single_boot (node,current_boot),
    CHECK (previous_boot <> current_boot),
    CHECK (shutdown_ms IS NULL OR shutdown_ms < LEAST(ssh_listen_ms,multi_user_ms)),
    FOREIGN KEY (node,event_id) REFERENCES power_events(node,event_id)
) ENGINE=InnoDB;
-- SSH availability is weaker evidence. A watcher can only append those observations.
CREATE TABLE IF NOT EXISTS power_ssh_observations (
    node BINARY(16) NOT NULL, event_id BINARY(32) NOT NULL,
    phase ENUM('unavailable','observed') NOT NULL,
    at_ms BIGINT UNSIGNED NOT NULL,
    PRIMARY KEY (node,event_id,phase),
    FOREIGN KEY (node,event_id) REFERENCES power_events(node,event_id)
) ENGINE=InnoDB;
CREATE USER IF NOT EXISTS 'skyline-watch'@'localhost' IDENTIFIED VIA unix_socket;
GRANT SELECT, INSERT ON skyline_ops.power_ssh_observations TO 'skyline-watch'@'localhost';
GRANT SELECT ON skyline_ops.power_ssh_observations TO 'os-web-baremetal'@'localhost';
GRANT SELECT ON skyline_ops.power_boot_journal TO 'os-web-baremetal'@'localhost';
