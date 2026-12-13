-- Initialize commerce_test database and hub_reader role
CREATE DATABASE commerce_test;

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'hub_reader') THEN
        CREATE ROLE hub_reader WITH LOGIN PASSWORD 'hub_reader_password';
    END IF;
END
$$;
