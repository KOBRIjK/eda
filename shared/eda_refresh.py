"""One persistent grant per consent. Keep spent digests until the grant ends."""
import hashlib
import secrets

import psycopg


def digest(token):
    return hashlib.sha256(token.encode('ascii')).digest()


class RefreshStore:
    def __init__(self, password):
        self.password = password

    def connect(self):
        return psycopg.connect(host='postgres', dbname='eda', user='eda_identity',
                               password=self.password, connect_timeout=4,
                               options='-csearch_path=public -cstatement_timeout=5000')

    def issue(self, client, resource, scope, subject, email):
        token = secrets.token_urlsafe(32)
        with self.connect() as c:
            c.execute("""DELETE FROM eda_refresh_sessions
                         WHERE idle_until <= now() OR expires_at <= now()""")
            session, = c.execute("""
                INSERT INTO eda_refresh_sessions(client_id,resource,scope,subject,email,current_hash)
                VALUES (%s,%s,%s,%s,%s,%s) RETURNING id
            """, (client, resource, scope, subject, email, digest(token))).fetchone()
            c.execute('INSERT INTO eda_refresh_tokens VALUES (%s,%s)', (digest(token), session))
        return token

    def rotate(self, token, client, resource, scope, issuer, valid):
        old = digest(token)
        with self.connect() as c:
            row = c.execute("""
                SELECT s.id,s.resource,s.scope,s.subject,s.email,s.current_hash
                FROM eda_refresh_tokens t JOIN eda_refresh_sessions s ON s.id=t.session_id
                WHERE t.digest=%s AND s.client_id=%s FOR UPDATE OF s
            """, (old, client)).fetchone()
            if not row:
                return None
            session, audience, granted, subject, email, current = row
            if old != current:
                # Commit revocation even when the caller receives invalid_grant.
                c.execute('DELETE FROM eda_refresh_sessions WHERE id=%s', (session,))
                return None
            if ((resource is not None and resource != audience)
                    or (scope is not None and set(scope.split()) != set(granted.split()))
                    or not valid(audience, granted, subject, email)):
                return None
            new = secrets.token_urlsafe(32)
            updated = c.execute("""
                UPDATE eda_refresh_sessions SET current_hash=%s,
                    idle_until=LEAST(expires_at,clock_timestamp()+interval '720 hours')
                WHERE id=%s AND idle_until>clock_timestamp() AND expires_at>clock_timestamp()
                    AND eda_refresh_allowed(%s, email, subject)
            """, (digest(new), session, issuer))
            if not updated.rowcount:
                c.execute('DELETE FROM eda_refresh_sessions WHERE id=%s', (session,))
                return None
            c.execute('INSERT INTO eda_refresh_tokens VALUES (%s,%s)', (digest(new), session))
            return audience, granted, subject, email, new
