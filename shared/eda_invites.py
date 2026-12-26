"""Local CLI administration of invitations. No MCP tools."""
import os
import re
import sys
from urllib.parse import urlsplit

import psycopg
from psycopg import sql

from eda_users import has_users, local_owner
import eda_registration

ROLE = 'eda_access'


def https_url(value):
    parsed = urlsplit(value)
    if (not value.startswith('https://') or not parsed.hostname or parsed.username is not None
            or '?' in value or '#' in value or not re.fullmatch(r'https://[A-Za-z0-9._:/~%-]+', value)):
        raise ValueError('Expected an HTTPS URL')
    return value


def normalize_email(value):
    if not isinstance(value, str) or len(value) > 254 or not re.fullmatch(
            r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", value):
        raise ValueError('Invalid email')
    return value.lower()


def access_role(c, role):
    return c.execute("""
        SELECT rolcanlogin AND NOT rolsuper AND NOT rolbypassrls AND NOT rolcreaterole
            AND NOT rolcreatedb AND NOT rolreplication
            AND NOT EXISTS (SELECT 1 FROM pg_auth_members WHERE member=r.oid)
        FROM pg_roles r WHERE rolname=%s
    """, (role,)).fetchone()


def setup(c, password, role=ROLE):
    """Run as the schema administrator after the explicit owner migration."""
    if len(password) < 32 or not has_users(c):
        raise ValueError('Owner migration and a dedicated password are required')
    local_owner(c, allow_invited=True)
    schema = sql.Identifier(c.execute('SELECT current_schema()').fetchone()[0])
    login = sql.Identifier(role)
    installed = c.execute("SELECT to_regclass(format('%I.eda_invitations',current_schema()))").fetchone()[0]
    existing = access_role(c, role)
    if installed:
        if existing != (True,):
            raise RuntimeError('Invalid access role')
        return
    if existing is not None:
        raise RuntimeError('Refusing to reuse an existing role')
    verifier = c.pgconn.encrypt_password(password.encode(), role.encode(), b'scram-sha-256').decode()
    c.execute(sql.SQL("""
        CREATE ROLE {login} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS PASSWORD {verifier};
        CREATE TABLE {s}.eda_invitations (
            email TEXT PRIMARY KEY,
            profile_id UUID NOT NULL UNIQUE DEFAULT gen_random_uuid(),
            owner_link BOOLEAN NOT NULL DEFAULT false,
            issuer TEXT NOT NULL,
            subject TEXT,
            expires_at TIMESTAMPTZ NOT NULL DEFAULT now() + interval '7 days',
            accepted_at TIMESTAMPTZ,
            revoked_at TIMESTAMPTZ,
            UNIQUE (issuer, subject),
            CHECK ((subject IS NULL) = (accepted_at IS NULL))
        );
        REVOKE ALL ON {s}.eda_invitations FROM PUBLIC;
        CREATE FUNCTION {s}.eda_admit(p_issuer text, p_subject text, p_email text)
            RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp AS $body$
        DECLARE
            invitation {s}.eda_invitations%ROWTYPE;
        BEGIN
            SELECT * INTO invitation FROM {s}.eda_invitations
                WHERE issuer = p_issuer AND email = p_email AND revoked_at IS NULL FOR UPDATE;
            IF NOT FOUND OR p_subject IS NULL OR btrim(p_subject) = '' THEN RETURN NULL; END IF;
            IF invitation.owner_link AND NOT EXISTS (
                SELECT 1 FROM {s}.users WHERE id = invitation.profile_id AND is_active AND is_admin
            ) THEN RETURN NULL; END IF;
            IF invitation.subject IS NULL THEN
                IF invitation.expires_at <= clock_timestamp() THEN RETURN NULL; END IF;
                UPDATE {s}.eda_invitations SET subject = p_subject, accepted_at = now()
                    WHERE email = p_email;
            ELSIF invitation.subject <> p_subject THEN
                RETURN NULL;
            END IF;
            RETURN invitation.profile_id;
        EXCEPTION WHEN unique_violation THEN RETURN NULL;
        END;
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_admit(text,text,text) FROM PUBLIC;
        GRANT USAGE ON SCHEMA {s} TO {login};
        GRANT EXECUTE ON FUNCTION {s}.eda_admit(text,text,text) TO {login}
    """).format(s=schema, login=login, verifier=sql.Literal(verifier)))


def enable_social(c, password, role='eda_identity'):
    """Only the issuer resolves sign-in methods. Actual admission stays in eda_admit."""
    if len(password) < 32:
        raise ValueError('Dedicated password required')
    schema = sql.Identifier(c.execute('SELECT current_schema()').fetchone()[0])
    login = sql.Identifier(role)
    existing = access_role(c, role)
    installed = c.execute("""SELECT to_regprocedure(
        format('%I.eda_social_allowed(text,text,text)', current_schema()))""").fetchone()[0]
    if not installed and existing is None:
        verifier = c.pgconn.encrypt_password(password.encode(), role.encode(), b'scram-sha-256').decode()
        c.execute(sql.SQL("""CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS PASSWORD {}""").format(login, sql.Literal(verifier)))
    elif not installed or existing != (True,):
        raise RuntimeError('Unexpected identity login')
    c.execute(sql.SQL("""
        CREATE TABLE IF NOT EXISTS {s}.eda_refresh_sessions (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            client_id text NOT NULL, resource text NOT NULL, scope text NOT NULL,
            subject text NOT NULL, email text NOT NULL,
            current_hash bytea NOT NULL,
            idle_until timestamptz NOT NULL DEFAULT now() + interval '720 hours',
            expires_at timestamptz NOT NULL DEFAULT now() + interval '4320 hours'
        );
        CREATE TABLE IF NOT EXISTS {s}.eda_refresh_tokens (
            digest bytea PRIMARY KEY,
            session_id uuid NOT NULL REFERENCES {s}.eda_refresh_sessions ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS eda_refresh_family ON {s}.eda_refresh_tokens(session_id);
        REVOKE ALL ON {s}.eda_refresh_sessions, {s}.eda_refresh_tokens FROM PUBLIC;
        GRANT SELECT, INSERT, DELETE, UPDATE(current_hash, idle_until)
            ON {s}.eda_refresh_sessions TO {login};
        GRANT SELECT, INSERT ON {s}.eda_refresh_tokens TO {login};
        CREATE OR REPLACE FUNCTION {s}.eda_refresh_allowed(provider text, address text, candidate text)
            RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp AS $body$
            SELECT EXISTS (
                SELECT 1 FROM {s}.eda_invitations i
                LEFT JOIN {s}.users u ON u.id=i.profile_id
                WHERE i.issuer=provider AND i.email=address AND i.subject=candidate
                    AND i.revoked_at IS NULL AND (u.id IS NULL OR u.is_active)
                    AND (NOT i.owner_link OR u.is_admin)
            )
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_refresh_allowed(text,text,text) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION {s}.eda_refresh_allowed(text,text,text) TO {login};
        CREATE TABLE IF NOT EXISTS {s}.eda_consents (
            profile_id uuid NOT NULL REFERENCES {s}.eda_invitations(profile_id),
            client_id text NOT NULL,
            request_key bytea NOT NULL,
            expires_at timestamptz NOT NULL,
            CHECK (octet_length(request_key)=32 OR
                   (request_key=''::bytea AND client_id='eda-account' AND expires_at='-infinity')),
            PRIMARY KEY (profile_id,client_id,request_key)
        );
        REVOKE ALL ON {s}.eda_consents FROM PUBLIC;
        CREATE OR REPLACE FUNCTION {s}.eda_consent(
            provider text, candidate text, address text, client text, fingerprint bytea,
            approve boolean, legacy_until bigint)
            RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp AS $body$
        DECLARE
            profile uuid;
        BEGIN
            -- The first consent precedes eda_admit. Never claim the invitation here.
            SELECT i.profile_id INTO profile FROM {s}.eda_invitations i
                LEFT JOIN {s}.users u ON u.id=i.profile_id
                WHERE i.issuer=provider AND i.email=address AND i.revoked_at IS NULL
                    AND (i.subject=candidate OR (i.subject IS NULL AND i.expires_at>now()))
                    AND (u.id IS NULL OR u.is_active)
                    AND (NOT i.owner_link OR (u.local_owner AND u.is_admin));
            IF NOT FOUND THEN RETURN false; END IF;
            IF approve THEN
                INSERT INTO {s}.eda_consents VALUES
                    (profile,client,fingerprint,now()+interval '4320 hours')
                ON CONFLICT (profile_id,client_id,request_key)
                    DO UPDATE SET expires_at=excluded.expires_at;
            ELSIF legacy_until IS NOT NULL AND client='eda-account'
                    AND to_timestamp(legacy_until) BETWEEN now() AND now()+interval '4320 hours'
                    AND NOT EXISTS (SELECT 1 FROM {s}.eda_consents
                        WHERE profile_id=profile AND client_id=client AND request_key=''::bytea) THEN
                -- A browser can import its old consent once, never extend or revive it.
                INSERT INTO {s}.eda_consents VALUES
                    (profile,client,fingerprint,to_timestamp(legacy_until))
                ON CONFLICT DO NOTHING;
            END IF;
            RETURN EXISTS (SELECT 1 FROM {s}.eda_consents
                WHERE profile_id=profile AND client_id=client AND request_key=fingerprint
                    AND expires_at>clock_timestamp());
        END;
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_consent(text,text,text,text,bytea,boolean,bigint) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION {s}.eda_consent(text,text,text,text,bytea,boolean,bigint) TO {login};
        CREATE TABLE IF NOT EXISTS {s}.eda_social_links (
            profile_id uuid NOT NULL REFERENCES {s}.eda_invitations(profile_id),
            method text NOT NULL CHECK (method IN ('google','yandex')),
            candidate text NOT NULL UNIQUE,
            address text NOT NULL UNIQUE,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (profile_id,method)
        );
        REVOKE ALL ON {s}.eda_social_links FROM PUBLIC;
        -- The web session table is installed independently by enable-account.
        -- PL/pgSQL defers looking it up until the account page is used.
        CREATE OR REPLACE FUNCTION {s}.eda_login_methods(
            p_issuer text, session_hash bytea, expected text, method_name text,
            external_id text, mailbox text, previous timestamptz)
            RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp AS $body$
        DECLARE
            actor {s}.eda_invitations%ROWTYPE;
        BEGIN
            SELECT i.* INTO actor FROM {s}.eda_invitations i
                JOIN {s}.users u ON u.id=i.profile_id
                JOIN {s}.eda_web_sessions w ON w.user_id=u.id
                WHERE i.issuer=p_issuer AND i.subject IS NOT NULL AND i.revoked_at IS NULL
                    AND u.is_active AND (NOT i.owner_link OR (u.local_owner AND u.is_admin))
                    AND w.digest=session_hash AND w.expires_at>clock_timestamp()
                    AND w.created_at + interval '4320 hours'>clock_timestamp()
                FOR UPDATE OF i, u, w;
            IF NOT FOUND THEN RETURN NULL; END IF;
            IF method_name IS NOT NULL THEN
                IF actor.subject IS DISTINCT FROM expected OR external_id=actor.subject
                    OR external_id IS NULL OR mailbox IS NULL OR method_name NOT IN ('google','yandex')
                    OR external_id !~ '^social:[a-f0-9]{{64}}$'
                    OR length(mailbox) NOT BETWEEN 3 AND 254
                    OR EXISTS (SELECT 1 FROM {s}.eda_invitations
                               WHERE subject=external_id OR (email=mailbox AND profile_id<>actor.profile_id))
                THEN RETURN NULL; END IF;
                IF previous IS NULL THEN
                    INSERT INTO {s}.eda_social_links(profile_id,method,candidate,address)
                        VALUES (actor.profile_id,method_name,external_id,mailbox) ON CONFLICT DO NOTHING;
                ELSE
                    -- Replacement is limited to password profiles and the exact link shown.
                    IF actor.subject LIKE 'social:%' THEN RETURN NULL; END IF;
                    UPDATE {s}.eda_social_links
                        SET candidate=external_id, address=mailbox, created_at=clock_timestamp()
                        WHERE profile_id=actor.profile_id AND method=method_name AND created_at=previous;
                END IF;
                IF NOT FOUND THEN RETURN NULL; END IF;
            END IF;
            RETURN (SELECT jsonb_build_object('id',actor.subject,'email',actor.email,
                        'links',COALESCE(jsonb_object_agg(method,address),'{{}}'::jsonb),
                        'versions',COALESCE(jsonb_object_agg(method,created_at),'{{}}'::jsonb))
                    FROM {s}.eda_social_links WHERE profile_id=actor.profile_id);
        EXCEPTION WHEN unique_violation THEN RETURN NULL;
        END;
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_login_methods(text,bytea,text,text,text,text,timestamptz) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION {s}.eda_login_methods(text,bytea,text,text,text,text,timestamptz) TO {login};
        -- Older callers can only read or insert, even during a rolling upgrade.
        CREATE OR REPLACE FUNCTION {s}.eda_login_methods(
            p_issuer text, session_hash bytea, expected text DEFAULT NULL,
            method_name text DEFAULT NULL, external_id text DEFAULT NULL, mailbox text DEFAULT NULL)
            RETURNS jsonb LANGUAGE sql SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp AS $body$
            SELECT {s}.eda_login_methods($1,$2,$3,$4,$5,$6,NULL::timestamptz)
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_login_methods(text,bytea,text,text,text,text) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION {s}.eda_login_methods(text,bytea,text,text,text,text) TO {login};
        CREATE OR REPLACE FUNCTION {s}.eda_linked_user(
            p_issuer text, method_name text, external_id text, mailbox text)
            RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp AS $body$
            SELECT jsonb_build_object('id',i.subject,'email',i.email)
                FROM {s}.eda_social_links l JOIN {s}.eda_invitations i USING (profile_id)
                JOIN {s}.users u ON u.id=i.profile_id
                WHERE l.method=method_name AND l.candidate=external_id AND l.address=mailbox
                    AND i.issuer=p_issuer AND i.subject IS NOT NULL AND i.revoked_at IS NULL
                    AND u.is_active AND (NOT i.owner_link OR (u.local_owner AND u.is_admin))
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_linked_user(text,text,text,text) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION {s}.eda_linked_user(text,text,text,text) TO {login};
        CREATE OR REPLACE FUNCTION {s}.eda_social_allowed(provider text, address text, candidate text)
            RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp AS $body$
            SELECT EXISTS (
                SELECT 1 FROM {s}.eda_invitations i
                WHERE i.issuer=provider AND i.email=address AND NOT i.owner_link
                    AND i.revoked_at IS NULL AND (
                        (i.subject IS NULL AND i.expires_at>now()) OR i.subject=candidate)
                    AND NOT EXISTS (SELECT 1 FROM {s}.eda_social_links l
                                    WHERE l.candidate=$3 OR (l.address=$2 AND l.profile_id<>i.profile_id))
                    AND NOT EXISTS (SELECT 1 FROM {s}.users u WHERE u.id=i.profile_id
                                    AND (NOT u.is_active OR u.local_owner OR u.is_admin))
            )
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_social_allowed(text,text,text) FROM PUBLIC;
        GRANT USAGE ON SCHEMA {s} TO {login};
        GRANT EXECUTE ON FUNCTION {s}.eda_social_allowed(text,text,text) TO {login}
    """).format(s=schema, login=login))
    eda_registration.install(c, schema, login)


def enable_data(c, role=ROLE):
    """Explicit upgrade of a stage-3 installation. Leave all existing invitations intact."""
    from meals.server import ensure_meal_details

    if access_role(c, role) != (True,):
        raise RuntimeError('Expected the restricted access login')
    local_owner(c, allow_invited=True)
    ensure_meal_details(c)
    schema = sql.Identifier(c.execute('SELECT current_schema()').fetchone()[0])
    login = sql.Identifier(role)
    c.execute(sql.SQL("""
        LOCK TABLE {s}.eda_invitations IN SHARE ROW EXCLUSIVE MODE;
        CREATE OR REPLACE FUNCTION {s}.eda_admit_data(p_issuer text, p_subject text, p_email text)
            RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp AS $body$
        DECLARE
            profile uuid;
            identity_key text := jsonb_build_array(p_issuer, p_subject)::text;
        BEGIN
            -- eda_admit holds the invitation row lock until this transaction ends.
            profile := {s}.eda_admit(p_issuer, p_subject, p_email);
            IF profile IS NULL THEN RETURN NULL; END IF;
            IF EXISTS (SELECT 1 FROM {s}.eda_invitations WHERE profile_id=profile AND owner_link) THEN
                RETURN (SELECT id FROM {s}.users WHERE id=profile AND local_owner AND is_admin AND is_active);
            END IF;
            INSERT INTO {s}.users(id, email, auth_subject) VALUES (profile, p_email, identity_key)
                ON CONFLICT DO NOTHING;
            RETURN (SELECT id FROM {s}.users WHERE id=profile AND email=p_email
                AND auth_subject=identity_key AND is_active AND NOT local_owner AND NOT is_admin);
        END;
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_admit_data(text,text,text) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION {s}.eda_admit_data(text,text,text) TO {login};

        CREATE OR REPLACE FUNCTION {s}.eda_invited() RETURNS boolean
            LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $body$
            SELECT EXISTS (SELECT 1 FROM {s}.eda_invitations
                WHERE profile_id=NULLIF(current_setting('eda.user_id', true),'')::uuid
                    AND accepted_at IS NOT NULL AND revoked_at IS NULL)
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_invited() FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION {s}.eda_invited() TO {login};
        DROP POLICY IF EXISTS require_invitation ON {s}.users;
        CREATE POLICY require_invitation ON {s}.users AS RESTRICTIVE FOR SELECT TO {login}
            USING ({s}.eda_invited());

        GRANT SELECT (id, is_active) ON {s}.users TO {login};
        GRANT SELECT, INSERT ON {s}.stock, {s}.events, {s}.operations,
            {s}.meals, {s}.meal_ingredients, {s}.meal_operations TO {login};
        GRANT UPDATE (quantity, nutrition, revision, updated_at) ON {s}.stock TO {login};
        GRANT UPDATE (result) ON {s}.operations TO {login};
        GRANT SELECT, INSERT, UPDATE (template, revision, updated_at) ON {s}.recipe_templates TO {login};
        GRANT SELECT, INSERT (settings), UPDATE (settings, revision, updated_at) ON {s}.nutrition_goals TO {login};
        GRANT UPDATE (name, grams, date, meal, note, status, recipe, nutrition, revision, updated_at)
            ON {s}.meals TO {login};
        GRANT DELETE ON {s}.meal_ingredients TO {login}
    """).format(s=schema, login=login))


def manage(c, action, email, issuer):
    email = normalize_email(email)
    if action in ('invite', 'invite-owner'):
        owner = local_owner(c, allow_invited=True) if action == 'invite-owner' else None
        result = c.execute("""
            INSERT INTO eda_invitations(email,issuer,profile_id,owner_link)
            VALUES (%s,%s,COALESCE(%s::uuid,gen_random_uuid()),%s)
            ON CONFLICT(email) DO UPDATE SET expires_at=now()+interval '7 days'
            WHERE eda_invitations.subject IS NULL AND eda_invitations.revoked_at IS NULL
                AND eda_invitations.issuer=excluded.issuer
                AND eda_invitations.owner_link=excluded.owner_link
        """, (email, issuer, owner, owner is not None))
        if not result.rowcount:
            raise ValueError('Invitation already bound or revoked')
        return 'invited'
    if action == 'revoke':
        c.execute('UPDATE eda_invitations SET revoked_at=COALESCE(revoked_at,now()) WHERE email=%s',
                  (email,))
    elif action != 'status':
        raise ValueError('Unknown action')
    row = c.execute("""
        SELECT CASE WHEN revoked_at IS NOT NULL THEN 'revoked'
                    WHEN accepted_at IS NOT NULL THEN 'accepted'
                    WHEN expires_at<=now() THEN 'expired' ELSE 'pending' END
        FROM eda_invitations WHERE email=%s
    """, (email,)).fetchone()
    return row[0] if row else 'absent'


def revoke_consent(c, email, client):
    # Block old cookies even when the profile has not imported one yet.
    if client == 'eda-account':
        c.execute("""INSERT INTO eda_consents
                     SELECT profile_id, 'eda-account', ''::bytea, '-infinity'::timestamptz
                     FROM eda_invitations WHERE email=%s ON CONFLICT DO NOTHING""", (email,))
    c.execute("""UPDATE eda_consents AS g SET expires_at='-infinity'
                 FROM eda_invitations AS i WHERE i.profile_id=g.profile_id
                 AND i.email=%s AND g.client_id=%s""", (email, client))


def main():
    try:
        import eda_mail
        code = None
        action, = sys.argv[1:]
        if action == 'setup-mcp':
            from eda_mcp_roles import provision
            provision()
            print('MCP database roles ready.')
            return
        if action == 'setup-recipes':
            from eda_recipes import provision
            provision()
            print('Recipe corpus and import login ready.')
            return
        issuer = https_url(os.environ['EDA_OAUTH_ISSUER'])
        with psycopg.connect(os.environ['EDA_DATABASE_URL']) as c:
            c.execute('SET LOCAL search_path TO public')
            if action == 'setup':
                setup(c, os.environ['EDA_ACCESS_PASSWORD'])
                result = 'ready'
            elif action == 'enable-social':
                enable_social(c, os.environ['EDA_IDENTITY_PASSWORD'])
                result = 'Social login ready'
            elif action in ('revoke-refresh', 'revoke-consent'):
                email = normalize_email(input('Email: ').strip())
                client = input('Client ID: ').strip()
                if action == 'revoke-refresh':
                    c.execute('DELETE FROM eda_refresh_sessions WHERE email=%s AND client_id=%s',
                              (email, client))
                    result = 'Refresh sessions removed'
                else:
                    result = 'Consent revoked'
                if action == 'revoke-consent' or c.execute("SELECT to_regclass('eda_consents')").fetchone()[0]:
                    revoke_consent(c, email, client)
            elif action == 'enable-account':
                try:
                    from website.backend.schema import enable_account
                except ModuleNotFoundError as error:
                    if error.name == 'website':
                        raise SystemExit('Account setup requires eda-web. Include compose.web.yaml.') from None
                    raise
                enable_account(c, ROLE)
                result = 'Account ready'
            elif action == 'enable-fatsecret':
                from eda_fatsecret_setup import enable_fatsecret
                enable_fatsecret(c, ROLE)
                result = 'FatSecret ready'
            elif action == 'enable-data':
                enable_data(c)
                result = 'data ready'
            elif action == 'enable-products':
                from eda_products import enable_products
                enable_products(c, ROLE)
                result = 'Product directory ready'
            else:
                email = normalize_email(input('Email: ').strip())
                result = manage(c, action, email, issuer)
                if action == 'invite' and eda_mail.enabled():
                    code = c.execute('SELECT eda_issue_registration(%s,%s)', (email, issuer)).fetchone()[0]
        if code:
            if not eda_mail.send_invitation(email, issuer.rstrip('/'), code):
                raise SystemExit('Invitation saved. Gmail submission unconfirmed. Check settings and renew.')
            result = 'Invitation saved and accepted by Gmail'
    except Exception:
        raise SystemExit('Access operation failed. Check owner migration, configuration and invitation status.') from None
    print(result)


if __name__ == '__main__':
    main()
