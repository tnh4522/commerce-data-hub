-- Initialize commerce_test database and hub_reader role
CREATE DATABASE commerce_test;

-- Membership is assigned separately to trusted operators, never to Metabase.
CREATE ROLE hub_checker NOLOGIN;

\getenv reader_password READER_PASSWORD
SELECT format('CREATE ROLE hub_reader LOGIN PASSWORD %L', :'reader_password')
WHERE NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'hub_reader')
\gexec
