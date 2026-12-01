-- Least-Privilege-Rollenmodell & PUBLIC-Hardening fuer inkasso-pg (ADR 0001 / Issue #3).
-- Ausfuehrung ausschliesslich unter inkasso_admin innerhalb einer Transaktion nach:
--   SELECT set_config('inkasso.app_pw', '<secret>', true);
--   SELECT set_config('inkasso.ro_pw', '<secret>', true);
--
-- Rollen:
--   inkasso_admin  : Bootstrap, DDL, Index-Build, Sequence-Sync (setval), expliziter Admin-Reset
--   inkasso_app    : SELECT/INSERT/UPDATE auf Tabellen, USAGE/SELECT auf Sequences (kein DELETE/TRUNCATE/DDL/setval)
--   inkasso_etl_ro : strikt lesend (CONNECT, USAGE, SELECT auf Tabellen & Views)
--   PUBLIC         : REVOKE ALL auf Datenbank, Schema public und Schema inkasso

DO $$
DECLARE
    v_app_pw TEXT := current_setting('inkasso.app_pw', false);
    v_ro_pw  TEXT := current_setting('inkasso.ro_pw', false);
    v_db     TEXT := current_database();
BEGIN
    IF length(trim(v_app_pw)) < 12 OR length(trim(v_ro_pw)) < 12 THEN
        RAISE EXCEPTION 'Rollen-Passwoerter muessen mindestens 12 Zeichen lang sein.';
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'inkasso_app') THEN
        EXECUTE format(
            'ALTER ROLE inkasso_app NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT LOGIN PASSWORD %L',
            v_app_pw
        );
    ELSE
        EXECUTE format(
            'CREATE ROLE inkasso_app NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT LOGIN PASSWORD %L',
            v_app_pw
        );
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'inkasso_etl_ro') THEN
        EXECUTE format(
            'ALTER ROLE inkasso_etl_ro NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT LOGIN PASSWORD %L',
            v_ro_pw
        );
    ELSE
        EXECUTE format(
            'CREATE ROLE inkasso_etl_ro NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT LOGIN PASSWORD %L',
            v_ro_pw
        );
    END IF;

    -- PUBLIC-Standardrechte explizit schliessen
    EXECUTE format('REVOKE ALL ON DATABASE %I FROM PUBLIC', v_db);
    REVOKE ALL ON SCHEMA public FROM PUBLIC;
    REVOKE ALL ON SCHEMA inkasso FROM PUBLIC;

    -- Idempotentes Zuruecksetzen bestehender Grants vor Neuvergabe
    EXECUTE format('REVOKE ALL ON DATABASE %I FROM inkasso_app, inkasso_etl_ro', v_db);
    REVOKE ALL ON SCHEMA public, inkasso FROM inkasso_app, inkasso_etl_ro;
    REVOKE ALL ON ALL TABLES IN SCHEMA inkasso FROM inkasso_app, inkasso_etl_ro;
    REVOKE ALL ON ALL SEQUENCES IN SCHEMA inkasso FROM inkasso_app, inkasso_etl_ro;

    -- Rechte fuer inkasso_app (schreibend ohne DELETE, TRUNCATE, DDL oder SEQUENCE UPDATE/setval)
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO inkasso_app', v_db);
    GRANT USAGE ON SCHEMA inkasso TO inkasso_app;
    GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA inkasso TO inkasso_app;
    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA inkasso TO inkasso_app;

    ALTER DEFAULT PRIVILEGES IN SCHEMA inkasso
        REVOKE ALL ON TABLES FROM inkasso_app;
    ALTER DEFAULT PRIVILEGES IN SCHEMA inkasso
        GRANT SELECT, INSERT, UPDATE ON TABLES TO inkasso_app;
    ALTER DEFAULT PRIVILEGES IN SCHEMA inkasso
        REVOKE ALL ON SEQUENCES FROM inkasso_app;
    ALTER DEFAULT PRIVILEGES IN SCHEMA inkasso
        GRANT USAGE, SELECT ON SEQUENCES TO inkasso_app;

    -- Rechte fuer inkasso_etl_ro (strikt lesend)
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO inkasso_etl_ro', v_db);
    GRANT USAGE ON SCHEMA inkasso TO inkasso_etl_ro;
    GRANT SELECT ON ALL TABLES IN SCHEMA inkasso TO inkasso_etl_ro;

    ALTER DEFAULT PRIVILEGES IN SCHEMA inkasso
        REVOKE ALL ON TABLES FROM inkasso_etl_ro;
    ALTER DEFAULT PRIVILEGES IN SCHEMA inkasso
        GRANT SELECT ON TABLES TO inkasso_etl_ro;
END $$;
