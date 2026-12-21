-- Apply as the migration owner in the dedicated staging database after the backend migration.
-- Set the new login's password privately after running this script.
BEGIN;

CREATE ROLE vtn_runtime LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO vtn_runtime;

GRANT SELECT ON
    public.records, public.deletion_events, public.auth_codes, public.users,
    public.corrections, public.story_versions, public.withdrawals, public.audit_log,
    public.consent_log, public.card_selections, public.metadata_reviews, public.questions
TO vtn_runtime;
GRANT INSERT ON
    public.records, public.deletion_events, public.auth_codes, public.users,
    public.corrections, public.story_versions, public.withdrawals, public.audit_log,
    public.consent_log, public.card_selections, public.metadata_reviews, public.questions
TO vtn_runtime;
GRANT UPDATE ON
    public.records, public.auth_codes, public.users, public.corrections,
    public.metadata_reviews, public.questions
TO vtn_runtime;
GRANT DELETE ON public.records, public.auth_codes, public.questions TO vtn_runtime;
GRANT USAGE ON SEQUENCE public.story_versions_row_id_seq TO vtn_runtime;

-- The server authorizes individual requests. Only its database login has these policies.
DO $$
DECLARE
    app_table text;
BEGIN
    FOREACH app_table IN ARRAY ARRAY[
        'records', 'deletion_events', 'auth_codes', 'users', 'corrections',
        'story_versions', 'withdrawals', 'audit_log', 'consent_log',
        'card_selections', 'metadata_reviews', 'questions'
    ]
    LOOP
        EXECUTE format(
            'CREATE POLICY vtn_runtime_access ON public.%I TO vtn_runtime USING (true) WITH CHECK (true)',
            app_table
        );
    END LOOP;
END;
$$;

COMMIT;
