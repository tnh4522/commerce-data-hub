-- Initialize commerce_test database and hub_reader role
CREATE DATABASE commerce_test;

\getenv reader_password READER_PASSWORD
SELECT format('CREATE ROLE hub_reader LOGIN PASSWORD %L', :'reader_password')
WHERE NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'hub_reader')
\gexec
