-- Bootstrap a fresh, disposable PostgreSQL cluster for the integration suite.
CREATE ROLE commerce_ci LOGIN PASSWORD 'ci-test';
CREATE ROLE hub_reader;

CREATE DATABASE commerce_test;
GRANT CONNECT, CREATE ON DATABASE commerce_test TO commerce_ci;

-- A second database lets the suite prove that a misdirected reset is refused.
CREATE DATABASE commerce_reset_probe;
REVOKE ALL ON DATABASE commerce_reset_probe FROM PUBLIC;
GRANT CONNECT ON DATABASE commerce_reset_probe TO commerce_ci;
\connect commerce_reset_probe
CREATE SCHEMA mart;
CREATE TABLE mart.reset_marker (value text);
INSERT INTO mart.reset_marker VALUES ('preserved');
GRANT USAGE ON SCHEMA mart TO commerce_ci;
GRANT SELECT ON mart.reset_marker TO commerce_ci;
