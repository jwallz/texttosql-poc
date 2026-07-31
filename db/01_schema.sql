-- =============================================================================
-- Text-to-SQL POC : contact data schema (PostgreSQL 12+)
-- =============================================================================
-- Design notes:
--   * seniority_level and company_size_band are STORED GENERATED columns.
--     They are derived from IMMUTABLE SQL functions, which means the derivation
--     rule lives in exactly one place (the DB) and can never drift from the
--     loader. This is what you asked about re: "a computed column to derive
--     C-suite / VP / Manager from job_title".
--   * The agent NEVER filters on raw job_title with LIKE. It filters on the
--     enum. Raw-title matching is available as a documented escape hatch only.
-- =============================================================================

CREATE SCHEMA IF NOT EXISTS marketing;
SET search_path TO marketing, public;

-- -----------------------------------------------------------------------------
-- Derivation functions
-- -----------------------------------------------------------------------------

-- Seniority tier from a free-text job title.
-- Order matters: the first matching branch wins.
--
-- The VP branch is deliberately evaluated BEFORE the C-Suite branch. Without
-- that ordering, "Executive Vice President" would match \mpresident\M and be
-- misclassified as C-Suite. This is exactly the kind of rule that has to live
-- in one place -- see tests/test_seniority_parity.py, which asserts this
-- function and its Python mirror agree on every title in the vocabulary.
--
-- \m and \M are PostgreSQL word boundaries, so 'VP' does not match
-- 'Development' and 'dir' does not match 'Director of...' twice.
CREATE OR REPLACE FUNCTION derive_seniority(title text)
RETURNS text
LANGUAGE sql
IMMUTABLE
STRICT
AS $$
  SELECT CASE
    WHEN title ~* '(\mvp\M|\msvp\M|\mevp\M|vice[[:space:]]+president|\mhead[[:space:]]+of\M)'
      THEN 'VP'
    -- C-level acronyms are enumerated rather than matched with a wildcard
    -- pattern like \mc[a-z]{1,3}o\M, which would also match words such as
    -- "cargo" and "casino".
    -- "owner" is deliberately absent: "Product Owner" is an IC title and is
    -- far more common in IT contact data than "Business Owner".
    WHEN title ~* '(\mchief\M|\mfounder\M|\mco-founder\M|\mpresident\M|\m(ceo|cto|cio|ciso|cdo|cfo|coo|cmo|cpo|cro|cao)\M)'
      THEN 'C-Suite'
    WHEN title ~* '(\mdirector\M|\mdir\M)'
      THEN 'Director'
    WHEN title ~* '(\mmanager\M|\mmgr\M|\mlead\M|\msupervisor\M|\mprincipal\M|\mstaff\M)'
      THEN 'Manager'
    ELSE 'Individual Contributor'
  END
$$;

COMMENT ON FUNCTION derive_seniority(text) IS
  'Maps a free-text job title to one of: C-Suite, VP, Director, Manager, Individual Contributor.';

-- Employee-count band. Bands match the ones buyers actually ask for.
CREATE OR REPLACE FUNCTION derive_size_band(n integer)
RETURNS text
LANGUAGE sql
IMMUTABLE
AS $$
  SELECT CASE
    WHEN n IS NULL      THEN 'Unknown'
    WHEN n <= 10        THEN '1-10'
    WHEN n <= 50        THEN '11-50'
    WHEN n <= 200       THEN '51-200'
    WHEN n <= 500       THEN '201-500'
    WHEN n <= 1000      THEN '501-1000'
    WHEN n <= 5000      THEN '1001-5000'
    WHEN n <= 10000     THEN '5001-10000'
    ELSE '10001+'
  END
$$;

COMMENT ON FUNCTION derive_size_band(integer) IS
  'Maps a raw employee headcount to a canonical company-size band.';

-- -----------------------------------------------------------------------------
-- Main table
-- -----------------------------------------------------------------------------

DROP TABLE IF EXISTS contacts CASCADE;

CREATE TABLE contacts (
    contact_id          bigserial PRIMARY KEY,

    -- person
    first_name          text        NOT NULL,
    last_name           text        NOT NULL,
    email               text        NOT NULL UNIQUE,
    phone               text,
    job_title           text        NOT NULL,
    job_function        text        NOT NULL,

    -- company
    company_name        text        NOT NULL,
    company_address     text,
    city                text        NOT NULL,
    state               text,
    country             text        NOT NULL,
    postal_code         text,
    industry            text        NOT NULL,
    employee_count      integer,

    -- derived (never written by the loader)
    seniority_level     text  GENERATED ALWAYS AS (derive_seniority(job_title))   STORED,
    company_size_band   text  GENERATED ALWAYS AS (derive_size_band(employee_count)) STORED,

    -- provenance / freshness (matters for a real data product)
    last_verified_at    date        NOT NULL DEFAULT CURRENT_DATE,
    created_at          timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE contacts IS
  'B2B marketing contact records for IT professionals. One row per person.';

-- -----------------------------------------------------------------------------
-- Indexes tuned for the filter shapes the agent produces
-- -----------------------------------------------------------------------------
CREATE INDEX idx_contacts_seniority   ON contacts (seniority_level);
CREATE INDEX idx_contacts_function    ON contacts (job_function);
CREATE INDEX idx_contacts_industry    ON contacts (industry);
CREATE INDEX idx_contacts_country     ON contacts (country);
CREATE INDEX idx_contacts_size_band   ON contacts (company_size_band);
CREATE INDEX idx_contacts_employees   ON contacts (employee_count);

-- The most common multi-column predicate: seniority + function + industry
CREATE INDEX idx_contacts_composite
    ON contacts (seniority_level, job_function, industry);

-- Trigram index so the job_title escape hatch does not table-scan.
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE INDEX idx_contacts_title_trgm
    ON contacts USING gin (job_title gin_trgm_ops);
CREATE INDEX idx_contacts_company_trgm
    ON contacts USING gin (company_name gin_trgm_ops);

-- -----------------------------------------------------------------------------
-- Read-only role for the agent.
--
-- This is the credential that ends up in a public web service, so treat it as
-- the last line of defence rather than a formality: if the prompt is
-- ever poisoned or the guard is bypassed, this role is what stops it doing
-- anything worse than reading contacts slowly.
--
-- scripts/load_data.py substitutes PG_RO_PASSWORD in place of the placeholder,
-- so the literal below never reaches a real database.
-- -----------------------------------------------------------------------------
-- Note the ELSE branch. An earlier version only created the role when it was
-- missing, which meant re-running the loader with a corrected PG_RO_PASSWORD
-- silently did nothing and the role kept its original password. The symptom is
-- "password authentication failed" from a connection string that looks exactly
-- right. Always assert the password rather than assuming.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'texttosql_ro') THEN
        CREATE ROLE texttosql_ro LOGIN PASSWORD 'change_me_before_use';
    ELSE
        ALTER ROLE texttosql_ro WITH LOGIN PASSWORD 'change_me_before_use';
    END IF;
END
$$;

GRANT CONNECT ON DATABASE CURRENT_CATALOG TO texttosql_ro;
GRANT USAGE  ON SCHEMA marketing          TO texttosql_ro;
GRANT SELECT ON marketing.contacts        TO texttosql_ro;

-- Explicitly deny everything else, including future tables.
ALTER DEFAULT PRIVILEGES IN SCHEMA marketing REVOKE ALL ON TABLES FROM texttosql_ro;
REVOKE CREATE ON SCHEMA marketing FROM texttosql_ro;

-- Role-level defaults. These are best-effort: through Neon's pooled endpoint
-- PgBouncer runs in transaction mode and shares server connections, so
-- role-level settings are not dependable. app/db.py therefore issues
-- SET LOCAL statement_timeout inside every transaction, which always applies.
-- Kept here anyway so direct (unpooled) sessions are also protected.
DO $$
BEGIN
    EXECUTE 'ALTER ROLE texttosql_ro SET statement_timeout = ''10s''';
    EXECUTE 'ALTER ROLE texttosql_ro SET search_path = ''marketing''';
EXCEPTION WHEN insufficient_privilege THEN
    RAISE NOTICE 'Skipped ALTER ROLE defaults (insufficient privilege). '
                 'SET LOCAL in app/db.py still enforces the timeout.';
END
$$;
