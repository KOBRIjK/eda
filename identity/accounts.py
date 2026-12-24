"""Private identity configuration. The file format is compatible with the original CLI."""
import hashlib
import hmac
import json
import re
import secrets
import uuid

import psycopg
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm


def random_id():
    return secrets.token_urlsafe(32)


def initial():
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    jwk = RSAAlgorithm.to_jwk(key, as_dict=True)
    jwk.update(kid=str(uuid.uuid4()), alg='RS256', use='sig')
    return dict(key=jwk, cookieKey=random_id(), bindingKey=random_id(), users=[], clients=[])


def derive(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt.encode(), n=131072, r=8, p=1,
                          maxmem=192 * 1024**2, dklen=64).hex()


def binding(config, name, subject):
    return hmac.digest(config['bindingKey'].encode(), f'{name}:{subject}'.encode(), 'sha256').hex()


def add_user(config, email, password):
    email = email.strip().lower()
    if (len(email) > 254 or not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_\x60{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}", email)
            or not 14 <= len(password) <= 256 or any(u['email'] == email for u in config['users'])):
        raise ValueError('Invalid profile')
    salt = random_id()
    config['users'].append(dict(id=str(uuid.uuid4()), email=email, verifiedByAdmin=True,
                                salt=salt, hash=derive(password, salt)))


class Accounts:
    def __init__(self, config):
        self.config = config
        self.users, self.emails, self.links = {}, {}, {}
        for user in config['users']:
            if (user.get('verifiedByAdmin') is not True or user['id'] in self.users
                    or user['email'] in self.emails):
                raise ValueError('Invalid profile')
            self.users[user['id']] = self.emails[user['email']] = user
            for name in ('google', 'yandex'):
                if name in user:
                    code = user[name]
                    if not re.fullmatch('[a-f0-9]{64}', code) or code in self.links:
                        raise ValueError('Invalid binding')
                    self.links[code] = user

    @staticmethod
    def connect(password):
        return psycopg.connect(host='postgres', dbname='eda', user='eda_identity',
                               password=password, connect_timeout=4,
                               options='-csearch_path=public -cstatement_timeout=5000')

    def candidate(self, provider, subject):
        # Keep the manual linking code private even from relying parties.
        return 'social:' + binding(self.config, 'social:' + provider, subject)

    def known(self, user):
        local = self.users.get(user['id'])
        if local:
            return local['email'] == user['email']
        return user['id'].startswith(('social:', 'password:')) and user['email'] not in self.emails

    def has_password(self, subject):
        return subject in self.users or subject.startswith('password:')

    def consent_key(self, issuer, subject, email, client, redirect, resource, scopes):
        context = ['consent-v2', issuer, subject, email, client, redirect, resource, sorted(set(scopes))]
        message = json.dumps(context, separators=(',', ':')).encode()
        return hmac.digest(self.config['cookieKey'].encode(), message, 'sha256')

    def consent(self, password, issuer, subject, email, client, key, approve, legacy_until):
        with self.connect(password) as c:
            return c.execute('SELECT public.eda_consent(%s,%s,%s,%s,%s,%s,%s)',
                             (issuer, subject, email, client, key, approve, legacy_until)).fetchone()[0]

    def methods(self, password, issuer, session_hash, expected=None, pending=None):
        with self.connect(password) as c:
            if pending:
                args = (issuer, session_hash, expected, pending['name'], pending['candidate'], pending['email'])
                if 'previous' in pending:
                    return c.execute('SELECT public.eda_login_methods(%s,%s,%s,%s,%s,%s,%s::timestamptz)',
                                     (*args, pending['previous'])).fetchone()[0]
                return c.execute('SELECT public.eda_login_methods(%s,%s,%s,%s,%s,%s)', args).fetchone()[0]
            profile = c.execute('SELECT public.eda_login_methods(%s,%s)', (issuer, session_hash)).fetchone()[0]
        if profile and self.known(profile):
            local = self.users.get(profile['id'], {})
            for name in ('google', 'yandex'):
                if name in local:
                    profile['links'][name] = None
            return profile

    def invited(self, provider, subject, email, issuer, password):
        if not password or not email:
            return None
        candidate = self.candidate(provider, subject)
        with self.connect(password) as c:
            linked = c.execute('SELECT public.eda_linked_user(%s,%s,%s,%s)',
                               (issuer, provider, candidate, email)).fetchone()[0]
            if linked:
                if (self.known(linked) and provider not in self.users.get(linked['id'], {})
                        and (email not in self.emails or email == linked['email'])):
                    return linked
                return None
            if email in self.emails:
                return None
            allowed = c.execute('SELECT public.eda_social_allowed(%s,%s,%s)',
                                (issuer, email, candidate)).fetchone()[0]
        if allowed:
            return dict(id=candidate, email=email)

    def registration_email(self, database, issuer, proof):
        with self.connect(database) as c:
            email = c.execute('SELECT public.eda_registration_email(%s,%s)', (issuer, proof)).fetchone()[0]
        if email and email not in self.emails:
            return email

    def register(self, database, issuer, proof, email, password):
        if email in self.emails or not 14 <= len(password) <= 256:
            return None
        salt = random_id()
        verifier = derive(password, salt)
        with self.connect(database) as c:
            subject = c.execute('SELECT public.eda_register(%s,%s,%s,%s,%s)',
                                (issuer, email, proof, salt, verifier)).fetchone()[0]
        if subject:
            return dict(id=subject, email=email)

    def authenticate(self, email, password, database=None, issuer=None):
        email = email.strip().lower()
        user = self.emails.get(email)
        if not user and database and len(email) <= 254:
            with self.connect(database) as c:
                user = c.execute('SELECT public.eda_password_user(%s,%s)', (issuer, email)).fetchone()[0]
        expected = user['hash'] if user else '0' * 128
        actual = derive(password, user['salt'] if user else self.config['bindingKey'])
        if hmac.compare_digest(actual, expected) and user:
            return dict(id=user['id'], email=user['email'])


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))
