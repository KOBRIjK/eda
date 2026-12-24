"""Install guest registration alongside the existing identity functions."""
from psycopg import sql


def install(c, schema, login):
    c.execute(sql.SQL("""
        CREATE TABLE IF NOT EXISTS {s}.eda_registration_links (
            profile_id uuid PRIMARY KEY REFERENCES {s}.eda_invitations(profile_id),
            digest bytea NOT NULL UNIQUE CHECK (octet_length(digest)=32),
            valid_until timestamptz NOT NULL
        );
        CREATE TABLE IF NOT EXISTS {s}.eda_passwords (
            profile_id uuid PRIMARY KEY REFERENCES {s}.eda_invitations(profile_id),
            salt text NOT NULL CHECK (salt ~ '^[A-Za-z0-9_-]{{43}}$'),
            verifier text NOT NULL CHECK (verifier ~ '^[0-9a-f]{{128}}$')
        );
        REVOKE ALL ON {s}.eda_registration_links, {s}.eda_passwords FROM PUBLIC;

        -- Only the schema administrator and the admin-only branch of eda_account
        -- call this function. Issue and renew inside the invitation transaction.
        CREATE OR REPLACE FUNCTION {s}.eda_issue_registration(target text, provider text)
            RETURNS text LANGUAGE plpgsql SECURITY INVOKER
            SET search_path = pg_catalog, pg_temp AS $body$
        DECLARE
            secret text := replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', '');
            guest {s}.eda_invitations%ROWTYPE;
        BEGIN
            SELECT * INTO STRICT guest FROM {s}.eda_invitations
                WHERE email=target AND issuer=provider AND NOT owner_link AND subject IS NULL
                AND revoked_at IS NULL AND expires_at>clock_timestamp() FOR UPDATE;
            INSERT INTO {s}.eda_registration_links(profile_id,digest,valid_until)
                VALUES (guest.profile_id,sha256(convert_to(secret,'UTF8')),guest.expires_at)
                ON CONFLICT (profile_id) DO UPDATE
                    SET digest=excluded.digest,valid_until=excluded.valid_until;
            RETURN secret;
        END;
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_issue_registration(text,text) FROM PUBLIC;

        CREATE OR REPLACE FUNCTION {s}.eda_registration_email(provider text, proof bytea)
            RETURNS text LANGUAGE sql SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp AS $body$
            SELECT i.email FROM {s}.eda_registration_links l
                JOIN {s}.eda_invitations i USING (profile_id)
                WHERE l.digest=proof AND i.issuer=provider AND NOT i.owner_link
                    AND i.revoked_at IS NULL AND i.subject IS NULL
                    AND i.expires_at=l.valid_until AND i.expires_at>clock_timestamp()
                    AND NOT EXISTS (SELECT 1 FROM {s}.users u WHERE u.id=i.profile_id)
                    AND NOT EXISTS (SELECT 1 FROM {s}.eda_social_links a WHERE a.address=i.email)
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_registration_email(text,bytea) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION {s}.eda_registration_email(text,bytea) TO {login};

        CREATE OR REPLACE FUNCTION {s}.eda_register(
            provider text, target text, proof bytea, password_salt text, password_hash text)
            RETURNS text LANGUAGE plpgsql SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp AS $body$
        DECLARE
            guest uuid;
            principal text := 'password:' || gen_random_uuid()::text;
        BEGIN
            -- Serialize with renewal, revocation and the first OAuth admission.
            SELECT profile_id INTO guest FROM {s}.eda_invitations
                WHERE email=target AND issuer=provider AND NOT owner_link
                    AND subject IS NULL AND revoked_at IS NULL FOR UPDATE;
            IF NOT FOUND OR {s}.eda_registration_email(provider,proof) IS DISTINCT FROM target
                THEN RETURN NULL; END IF;
            INSERT INTO {s}.eda_passwords VALUES (guest,password_salt,password_hash);
            UPDATE {s}.eda_invitations SET subject=principal,accepted_at=clock_timestamp()
                WHERE profile_id=guest;
            DELETE FROM {s}.eda_registration_links WHERE profile_id=guest;
            RETURN principal;
        END;
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_register(text,text,bytea,text,text) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION {s}.eda_register(text,text,bytea,text,text) TO {login};

        CREATE OR REPLACE FUNCTION {s}.eda_password_user(provider text, target text)
            RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp AS $body$
            SELECT jsonb_build_object('id',i.subject,'email',i.email,'salt',p.salt,'hash',p.verifier)
                FROM {s}.eda_passwords p JOIN {s}.eda_invitations i USING (profile_id)
                LEFT JOIN {s}.users u ON u.id=i.profile_id
                WHERE i.issuer=provider AND i.email=target AND NOT i.owner_link
                    AND i.revoked_at IS NULL AND i.subject LIKE 'password:%'
                    AND (u.id IS NULL OR (u.is_active AND NOT u.is_admin AND NOT u.local_owner))
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_password_user(text,text) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION {s}.eda_password_user(text,text) TO {login}
    """).format(s=schema, login=login))
