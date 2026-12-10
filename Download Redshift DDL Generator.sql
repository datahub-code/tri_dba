-- REDSHIFT PROVISIONED: DDL DISCOVERY AND GENERATION
-- Read-only. Run in DBeaver connected to ANY local database on the source cluster.
-- Results are SQL text, not executed. Export each result grid to a file if desired.
-- IMPORTANT: This script does not produce full CREATE TABLE definitions in one pass.
-- Run the generated SHOW TABLE commands while connected to the corresponding database.
-- For automatic multi-database file export and restore, use redshift_ddl_migrator.py.

-- 1. GLOBAL DATABASE CREATION DDL (local databases only)
SELECT database_name,
       'CREATE DATABASE "' || REPLACE(database_name, '"', '""') || '";' AS database_ddl
FROM svv_redshift_databases
WHERE database_type = 'local'
ORDER BY database_name;

-- 2. GLOBAL SCHEMA CREATION DDL
-- Each statement must be executed while connected to its database.
SELECT s.database_name, s.schema_name,
       'CREATE SCHEMA "' || REPLACE(s.schema_name, '"', '""') || '";' AS schema_ddl
FROM svv_all_schemas s
JOIN svv_redshift_databases d ON d.database_name = s.database_name
WHERE d.database_type = 'local'
  AND s.schema_type = 'local'
  AND s.schema_name <> 'public'
  AND s.schema_name <> 'information_schema'
  AND LEFT(s.schema_name, 3) <> 'pg_'
ORDER BY s.database_name, s.schema_name;

-- 3. GLOBAL TABLE INVENTORY + COMMANDS TO EXTRACT EXACT TABLE DDL
-- Execute each SHOW TABLE command against the corresponding database.
-- SHOW TABLE output contains CREATE TABLE, ENCODE, DISTSTYLE, SORTKEY, etc.
SELECT t.database_name, t.schema_name, t.table_name,
       'SHOW TABLE "' || REPLACE(t.schema_name, '"', '""') || '"."' ||
       REPLACE(t.table_name, '"', '""') || '";' AS show_table_command
FROM svv_redshift_tables t
JOIN svv_redshift_databases d ON d.database_name = t.database_name
WHERE d.database_type = 'local'
  AND UPPER(t.table_type) = 'TABLE'
  AND t.schema_name <> 'information_schema'
  AND LEFT(t.schema_name, 3) <> 'pg_'
ORDER BY t.database_name, t.schema_name, t.table_name;

-- 4. OPTIONAL: COUNTS TO CHECK COMPLETENESS
SELECT database_name, COUNT(*) AS table_count
FROM svv_redshift_tables
WHERE UPPER(table_type) = 'TABLE'
  AND LEFT(schema_name, 3) <> 'pg_'
GROUP BY database_name
ORDER BY database_name;

-- RESTORE ORDER ON TARGET:
-- A. Run database_ddl statements, one at a time (do not use an explicit transaction).
-- B. Connect to each new database and run its schema_ddl statements.
-- C. Run the CREATE TABLE statements returned by SHOW TABLE for that database.
-- CAUTION: Existing objects, ownership, grants, views, procedures and table data
-- are not handled by this SQL script. Review generated statements before execution.
