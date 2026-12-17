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

    def invited(self, provider, subject, email, issuer, password):
        if not password or not email or email in self.emails:
            return None
        # Keep the manual linking code private even from relying parties.
        candidate = 'social:' + binding(self.config, 'social:' + provider, subject)
        with psycopg.connect(host='postgres', dbname='eda', user='eda_identity',
                             password=password, connect_timeout=4) as c:
            allowed = c.execute('SELECT public.eda_social_allowed(%s,%s,%s)',
                                (issuer, email, candidate)).fetchone()[0]
        if allowed:
            return dict(id=candidate, email=email)

    def authenticate(self, email, password):
        user = self.emails.get(email.strip().lower())
        expected = user['hash'] if user else '0' * 128
        actual = derive(password, user['salt'] if user else self.config['bindingKey'])
        if hmac.compare_digest(actual, expected):
            return user


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))
