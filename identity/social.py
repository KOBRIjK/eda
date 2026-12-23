import base64
import hashlib
import hmac
import re
import time
from urllib.parse import urlencode

import httpx
import jwt

from accounts import random_id

ISSUER = 'https://eda.ibiskander.ru'
YANDEX_DOMAINS = ('yandex.ru', 'ya.ru', 'yandex.com', 'yandex.by', 'yandex.kz')
ENDPOINTS = {
    'google': ('https://accounts.google.com/o/oauth2/v2/auth', 'https://oauth2.googleapis.com/token', 'openid'),
    'yandex': ('https://oauth.yandex.ru/authorize', 'https://oauth.yandex.ru/token', 'login:info'),
}


def challenge(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')


def providers(env):
    result = {}
    for name in ENDPOINTS:
        client = env.get(name.upper() + '_CLIENT_ID')
        secret = env.get(name.upper() + '_CLIENT_SECRET')
        if bool(client) != bool(secret):
            raise ValueError('Incomplete social credentials')
        if client:
            result[name] = (client, secret)
    return result


def callback(name):
    return ISSUER + '/login/' + name


def trusted_email(name, profile):
    """An external mailbox attached to a provider may have changed owners."""
    value = profile.get('email' if name == 'google' else 'default_email')
    if not isinstance(value, str) or not value.isascii() or len(value) > 254:
        return None
    email = value.lower()
    if not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_\x60{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}", email):
        return None
    domain = email.split('@')[1]
    if name == 'google':
        hosted = profile.get('hd')
        if profile.get('email_verified') is True and (
                domain == 'gmail.com' or (isinstance(hosted, str) and hosted.lower() == domain)):
            return email
    elif name == 'yandex' and domain in YANDEX_DOMAINS:
        emails = profile.get('emails')
        if isinstance(emails, list) and value in emails:
            return email


def start(name, client, *, request_email=False, choose=False):
    flow = dict(name=name, state=random_id(), nonce=random_id(), verifier=random_id(),
                expires=time.monotonic() + 300)
    authorize, _, scope = ENDPOINTS[name]
    if request_email:
        scope += ' email' if name == 'google' else ' login:email'
    params = dict(client_id=client, redirect_uri=callback(name), response_type='code',
                  scope=scope, state=flow['state'], code_challenge_method='S256',
                  code_challenge=challenge(flow['verifier']))
    if name == 'google':
        params['nonce'] = flow['nonce']
    if choose:
        params.update({'prompt': 'select_account'} if name == 'google' else {'force_confirm': 'yes'})
    return flow, authorize + '?' + urlencode(params)


async def identify(flow, code, credentials, transport=None):
    name = flow['name']
    client, secret = credentials
    async with httpx.AsyncClient(timeout=8, follow_redirects=False, transport=transport) as http:
        result = await http.post(ENDPOINTS[name][1], data=dict(
            client_id=client, client_secret=secret, grant_type='authorization_code', code=code,
            redirect_uri=callback(name), code_verifier=flow['verifier']))
        data = result.raise_for_status().json()
        if name == 'google':
            token = data['id_token']
            kid = jwt.get_unverified_header(token)['kid']
            keys = await http.get('https://www.googleapis.com/oauth2/v3/certs')
            key = jwt.PyJWKSet.from_dict(keys.raise_for_status().json())[kid].key
            claims = jwt.decode(token, key, algorithms=['RS256'], audience=client,
                                issuer=['https://accounts.google.com', 'accounts.google.com'],
                                options={'require': ['exp', 'iat', 'sub', 'nonce']})
            if (not hmac.compare_digest(claims['nonce'], flow['nonce'])
                    or claims.get('azp', client) != client or time.time() - claims['iat'] > 600):
                raise ValueError('Invalid identity')
            subject = claims['sub']
        else:
            if not data['access_token']:
                raise ValueError('Missing token')
            result = await http.get('https://login.yandex.ru/info?format=json',
                                    headers={'Authorization': 'OAuth ' + data['access_token']})
            profile = result.raise_for_status().json()
            if profile['client_id'] != client:
                raise ValueError('Invalid identity')
            subject = profile['id']
        if not isinstance(subject, str) or not subject:
            raise ValueError('Missing subject')
        return subject, trusted_email(name, claims if name == 'google' else profile)
