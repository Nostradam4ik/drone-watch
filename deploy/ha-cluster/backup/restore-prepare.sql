-- Крок відновлення з резервної копії: на ПОТОЧНОМУ лідері PostgreSQL під суперкористувачем postgres, СЕРВІСИ ЗУПИНЕНІ.
-- Стара БД не видаляється, а перейменовується (psql -v old=dronewatch_old_РРРРММДД): її приберіть самі, коли переконаєтесь.
-- Далі: pg_restore --exit-on-error --no-owner --no-privileges --role=dw_owner -d dronewatch копія.dump, потім ../postgres-roles.sql.
\set ON_ERROR_STOP on
SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'dronewatch' AND pid <> pg_backend_pid();
ALTER DATABASE dronewatch RENAME TO :"old";
CREATE DATABASE dronewatch OWNER dw_owner;
REVOKE ALL ON DATABASE dronewatch FROM PUBLIC;
GRANT CONNECT ON DATABASE dronewatch TO dw_app;
SELECT format('GRANT CONNECT ON DATABASE dronewatch TO dw_backup') WHERE EXISTS (SELECT FROM pg_roles WHERE rolname = 'dw_backup') \gexec
\connect dronewatch
ALTER SCHEMA public OWNER TO dw_owner;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO dw_app;
