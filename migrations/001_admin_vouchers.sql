-- Apply once as the schema owner. The application role does not run DDL.
BEGIN;
CREATE SCHEMA vedavector_vouchers;
SET LOCAL search_path = vedavector_vouchers, pg_catalog;

CREATE TABLE admin_store (
    id integer PRIMARY KEY CHECK (id=1),
    version integer NOT NULL CHECK (version=1)
);
INSERT INTO admin_store VALUES (1,1);

CREATE TABLE admin_sessions (
    chat bigint NOT NULL,
    sender bigint NOT NULL,
    expires bigint NOT NULL,
    tries integer NOT NULL,
    PRIMARY KEY (chat,sender)
);
CREATE TABLE admin_updates (id bigint PRIMARY KEY, seen bigint NOT NULL);
CREATE TABLE admin_attempts (attempted bigint NOT NULL);
CREATE TABLE admin_totp (id integer PRIMARY KEY CHECK (id=1), high_step bigint NOT NULL);
CREATE TABLE admin_vouchers (
    digest text PRIMARY KEY,
    issued bigint NOT NULL,
    expires bigint NOT NULL,
    redeemed bigint,
    paid_until text
);
COMMIT;
