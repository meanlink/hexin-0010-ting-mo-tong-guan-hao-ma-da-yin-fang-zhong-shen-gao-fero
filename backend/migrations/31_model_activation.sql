ALTER TABLE serial_rolls
    ADD COLUMN active_signature VARCHAR(64) NULL,
    ADD COLUMN model_revision INT NOT NULL DEFAULT 0,
    ADD CONSTRAINT fk_serial_active_model FOREIGN KEY (active_signature) REFERENCES model_runs(signature);
ALTER TABLE model_runs
    MODIFY evaluation MEDIUMTEXT NOT NULL,
    ADD COLUMN is_active TINYINT(1) NOT NULL DEFAULT 0,
    ADD COLUMN review_acknowledged TINYINT(1) NOT NULL DEFAULT 0,
    ADD COLUMN reviewed_by VARCHAR(150) NULL,
    ADD COLUMN reviewed_at TIMESTAMP(6) NULL,
    ADD COLUMN activated_by VARCHAR(150) NULL,
    ADD COLUMN activated_at TIMESTAMP(6) NULL;
CREATE TABLE IF NOT EXISTS model_reviews (
    roll_code VARCHAR(18) NOT NULL,
    signature VARCHAR(64) NOT NULL,
    reviewed_by VARCHAR(150) NOT NULL,
    base_signature VARCHAR(64) NULL,
    base_revision INT NOT NULL DEFAULT 0,
    acknowledged TINYINT(1) NOT NULL DEFAULT 1,
    note VARCHAR(240) NOT NULL DEFAULT '',
    reviewed_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (roll_code, signature, reviewed_by),
    FOREIGN KEY (roll_code) REFERENCES serial_rolls(code),
    FOREIGN KEY (signature) REFERENCES model_runs(signature)
);
CREATE TABLE IF NOT EXISTS model_active_versions (
    roll_code VARCHAR(18) PRIMARY KEY,
    active_signature VARCHAR(64) NOT NULL,
    revision INT NOT NULL DEFAULT 1,
    acknowledged TINYINT(1) NOT NULL DEFAULT 0,
    activated_by VARCHAR(150) NOT NULL,
    note VARCHAR(240) NOT NULL DEFAULT '',
    activated_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    FOREIGN KEY (roll_code) REFERENCES serial_rolls(code),
    FOREIGN KEY (active_signature) REFERENCES model_runs(signature)
);
CREATE TABLE IF NOT EXISTS model_activation_history (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    roll_code VARCHAR(18) NOT NULL,
    signature VARCHAR(64) NOT NULL,
    base_signature VARCHAR(64) NULL,
    revision INT NOT NULL,
    activated_by VARCHAR(150) NOT NULL,
    note VARCHAR(240) NOT NULL DEFAULT '',
    created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    FOREIGN KEY (roll_code) REFERENCES serial_rolls(code),
    FOREIGN KEY (signature) REFERENCES model_runs(signature)
);
