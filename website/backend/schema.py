"""Install the private web session and account operations in the current schema."""
from psycopg import sql

from eda_invites import access_role
from eda_users import local_owner


def enable_account(c, role):
    if access_role(c, role) != (True,):
        raise RuntimeError('Expected the restricted access login')
    local_owner(c, allow_invited=True)
    if not c.execute("""SELECT to_regprocedure(
            format('%I.eda_admit_data(text,text,text)', current_schema()))""").fetchone()[0]:
        raise RuntimeError('Enable data access first')
    schema = sql.Identifier(c.execute('SELECT current_schema()').fetchone()[0])
    c.execute(sql.SQL("""
        CREATE TABLE IF NOT EXISTS {s}.eda_web_sessions (
            user_id uuid NOT NULL REFERENCES {s}.users(id)
                DEFAULT NULLIF(current_setting('eda.user_id', true),'')::uuid,
            digest bytea PRIMARY KEY, expires_at timestamptz NOT NULL
        );
        ALTER TABLE {s}.eda_web_sessions ENABLE ROW LEVEL SECURITY;
        ALTER TABLE {s}.eda_web_sessions FORCE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS own_session ON {s}.eda_web_sessions;
        CREATE POLICY own_session ON {s}.eda_web_sessions TO {login}
            USING (user_id = (SELECT id FROM {s}.users WHERE is_active))
            WITH CHECK (user_id = (SELECT id FROM {s}.users WHERE is_active));
        GRANT SELECT, INSERT, DELETE ON {s}.eda_web_sessions TO {login};

        CREATE OR REPLACE FUNCTION {s}.eda_account(op text, target text, session_hash bytea)
            RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp AS $body$
        DECLARE
            actor uuid := NULLIF(current_setting('eda.user_id',true),'')::uuid;
            admin boolean;
            address text;
            provider text;
            guest uuid;
        BEGIN
            SELECT u.local_owner AND u.is_admin AND i.owner_link, i.email, i.issuer
                INTO admin, address, provider
                FROM {s}.users u JOIN {s}.eda_invitations i ON i.profile_id=u.id
                JOIN {s}.eda_web_sessions w ON w.user_id=u.id
                WHERE u.id=actor AND u.is_active AND i.accepted_at IS NOT NULL AND i.revoked_at IS NULL
                    AND w.digest=session_hash AND w.expires_at>clock_timestamp();
            IF NOT FOUND THEN RETURN NULL; END IF;
            IF op='profile' THEN
                RETURN jsonb_build_object('email',address,'admin',admin,'connection',(
                    SELECT updated_at::text FROM {s}.connector_state
                    WHERE user_id=actor AND key='fatsecret_token'));
            END IF;
            IF op='disconnect' THEN
                DELETE FROM {s}.connector_state WHERE user_id=actor AND key='fatsecret_token'
                    AND updated_at::text=target;
                IF NOT FOUND THEN RETURN NULL; END IF;
                DELETE FROM {s}.eda_fatsecret_pending WHERE user_id=actor;
                RETURN to_jsonb(true);
            END IF;
            IF NOT admin THEN RETURN NULL; END IF;
            IF op='members' THEN
                RETURN COALESCE((SELECT jsonb_agg(jsonb_build_object('email',i.email,'state',
                    CASE WHEN i.revoked_at IS NOT NULL THEN 'revoked'
                         WHEN NOT u.is_active THEN 'paused'
                         WHEN i.accepted_at IS NOT NULL AND u.id IS NULL THEN 'accepted'
                         WHEN i.accepted_at IS NOT NULL THEN 'active'
                         WHEN i.expires_at<=now() THEN 'expired' ELSE 'pending' END,
                    'until',to_char(i.expires_at AT TIME ZONE 'Europe/Moscow','DD.MM.YYYY HH24:MI'))
                    ORDER BY i.email) FROM {s}.eda_invitations i
                    LEFT JOIN {s}.users u ON u.id=i.profile_id
                    WHERE i.issuer=provider AND NOT i.owner_link AND i.profile_id<>actor), '[]'::jsonb);
            END IF;
            IF target=address OR target IS NULL THEN RETURN NULL; END IF;
            IF op='invite' THEN
                INSERT INTO {s}.eda_invitations(email,issuer) VALUES (target,provider)
                    ON CONFLICT(email) DO UPDATE SET expires_at=now()+interval '7 days'
                    WHERE NOT eda_invitations.owner_link AND eda_invitations.subject IS NULL
                        AND eda_invitations.revoked_at IS NULL AND eda_invitations.issuer=provider;
                RETURN to_jsonb(FOUND);
            END IF;
            SELECT profile_id INTO guest FROM {s}.eda_invitations WHERE email=target
                AND issuer=provider AND NOT owner_link AND profile_id<>actor AND revoked_at IS NULL
                FOR UPDATE;
            IF NOT FOUND THEN RETURN NULL; END IF;
            IF op='revoke' THEN
                UPDATE {s}.eda_invitations SET revoked_at=now() WHERE profile_id=guest;
            ELSIF op IN ('pause','resume') THEN
                UPDATE {s}.users SET is_active=(op='resume')
                    WHERE id=guest AND NOT is_admin AND NOT local_owner AND is_active=(op='pause');
                IF NOT FOUND THEN RETURN NULL; END IF;
            ELSE RETURN NULL;
            END IF;
            DELETE FROM {s}.eda_web_sessions WHERE user_id=guest;
            RETURN to_jsonb(true);
        END;
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_account(text,text,bytea) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION {s}.eda_account(text,text,bytea) TO {login}
    """).format(s=schema, login=sql.Identifier(role)))
