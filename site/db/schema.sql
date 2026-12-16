-- Use the local MariaDB socket only. Neither account may edit archived facts.
CREATE DATABASE IF NOT EXISTS skyline_ops CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;
CREATE TABLE IF NOT EXISTS skyline_ops.power_events (
    node BINARY(16) NOT NULL,
    at_ms BIGINT UNSIGNED NOT NULL,
    anchor TINYINT UNSIGNED NOT NULL,
    event_id BINARY(32) NOT NULL,
    fact JSON NOT NULL,
    PRIMARY KEY (node, event_id),
    INDEX operations (node, anchor, at_ms, event_id),
    INDEX timeline (node, at_ms, event_id)
) ENGINE=InnoDB;
CREATE USER IF NOT EXISTS 'skyline-power'@'localhost' IDENTIFIED VIA unix_socket;
CREATE USER IF NOT EXISTS 'os-web-baremetal'@'localhost' IDENTIFIED VIA unix_socket;
GRANT INSERT ON skyline_ops.power_events TO 'skyline-power'@'localhost';
GRANT SELECT ON skyline_ops.power_events TO 'os-web-baremetal'@'localhost';
