"""Explicit FatSecret grants for the data service. No direct connector_state access."""
from psycopg import sql

from eda_users import local_owner


def enable_fatsecret(c, role):
    from eda_invites import access_role
    if access_role(c, role) != (True,):
        raise RuntimeError('Expected the restricted access login')
    owner = local_owner(c, allow_invited=True)
    if not c.execute("""
        SELECT 1 FROM connector_state WHERE user_id=%s AND key='fatsecret_credentials'
            AND length(value->>'consumer_key')>0 AND length(value->>'consumer_secret')>0
    """, (owner,)).fetchone():
        raise ValueError('Configure the FatSecret application before enabling access')
    schema = sql.Identifier(c.execute('SELECT current_schema()').fetchone()[0])
    c.execute(sql.SQL("""
        CREATE TABLE IF NOT EXISTS {s}.eda_fatsecret_pending (
            user_id uuid PRIMARY KEY REFERENCES {s}.users(id)
                DEFAULT NULLIF(current_setting('eda.user_id', true),'')::uuid,
            digest bytea NOT NULL,
            expires_at timestamptz NOT NULL DEFAULT now() + interval '10 minutes'
        );
        ALTER TABLE {s}.eda_fatsecret_pending ENABLE ROW LEVEL SECURITY;
        ALTER TABLE {s}.eda_fatsecret_pending FORCE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS own_pending ON {s}.eda_fatsecret_pending;
        CREATE POLICY own_pending ON {s}.eda_fatsecret_pending TO {login}
            USING (user_id = (SELECT id FROM {s}.users WHERE is_active))
            WITH CHECK (user_id = (SELECT id FROM {s}.users WHERE is_active));
        GRANT SELECT, INSERT, UPDATE, DELETE ON {s}.eda_fatsecret_pending TO {login};

        CREATE OR REPLACE FUNCTION {s}.eda_fatsecret_state() RETURNS jsonb
            LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $body$
            SELECT jsonb_build_object(
                'credentials', (SELECT jsonb_build_object('consumer_key', a.value->>'consumer_key',
                                                          'consumer_secret', a.value->>'consumer_secret')
                    FROM {s}.connector_state a JOIN {s}.users owner ON owner.id=a.user_id
                    WHERE owner.local_owner AND owner.is_admin AND owner.is_active
                      AND a.key='fatsecret_credentials'),
                'token', (SELECT value FROM {s}.connector_state
                          WHERE user_id=u.id AND key='fatsecret_token'),
                'defaults', (SELECT value FROM {s}.connector_state
                             WHERE user_id=u.id AND key='fatsecret_weight_defaults'))
            FROM {s}.users u WHERE u.id=NULLIF(current_setting('eda.user_id',true),'')::uuid
              AND u.is_active AND {s}.eda_invited()
        $body$;
        CREATE OR REPLACE FUNCTION {s}.eda_save_fatsecret(grant_data jsonb) RETURNS boolean
            LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $body$
        BEGIN
            INSERT INTO {s}.connector_state(user_id,key,value)
            SELECT id, 'fatsecret_token', jsonb_build_object('oauth_token', grant_data->>'oauth_token',
                'oauth_token_secret', grant_data->>'oauth_token_secret')
            FROM {s}.users WHERE id=NULLIF(current_setting('eda.user_id',true),'')::uuid
                AND is_active AND {s}.eda_invited()
                AND length(grant_data->>'oauth_token')>0 AND length(grant_data->>'oauth_token_secret')>0
            ON CONFLICT(user_id,key) DO NOTHING;
            RETURN FOUND;
        END;
        $body$;
        REVOKE ALL ON FUNCTION {s}.eda_fatsecret_state(), {s}.eda_save_fatsecret(jsonb) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION {s}.eda_fatsecret_state(), {s}.eda_save_fatsecret(jsonb) TO {login}
    """).format(s=schema, login=sql.Identifier(role)))
