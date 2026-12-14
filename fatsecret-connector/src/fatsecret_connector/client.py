"""FatSecret HTTP transport; never logs signed URLs or credentials."""
import json
import os
from datetime import date

import requests
from requests_oauthlib import OAuth1Session

from .config import Settings

BASE = 'https://platform.fatsecret.com/rest/'


def days(value):
    return (date.fromisoformat(value) - date(1970, 1, 1)).days


class FatSecretClient:
    def __init__(self, settings: Settings, *, personal_token: dict | None = None):
        self.settings = settings
        self._personal_token = personal_token

    def session(self, token=None, *, callback_uri=None, verifier=None, signature_type='AUTH_HEADER'):
        key = self.settings.consumer_key
        secret = self.settings.consumer_secret
        if not key or not secret:
            raise RuntimeError('FatSecret OAuth consumer key and secret are required. See the account setup instructions.')
        token = token or {}
        return OAuth1Session(key, client_secret=secret, callback_uri=callback_uri, verifier=verifier,
                             signature_type=signature_type,
                             resource_owner_key=token.get('oauth_token'),
                             resource_owner_secret=token.get('oauth_token_secret'))

    def api(self, path, params, write=False, *, method: str | None = None):
        method = method or ('POST' if write else 'GET')
        if method not in ('GET', 'POST', 'DELETE'):
            raise ValueError('Unsupported HTTP method')
        if self._personal_token is not None:
            token = self._personal_token
            if not all(token.get(k) for k in ('oauth_token', 'oauth_token_secret')):
                raise RuntimeError('Connect your own FatSecret account first')
        elif os.environ.get('EDA_DATABASE_URL'):
            from eda_state import load_state
            token = load_state('fatsecret_token')
            if not token:
                raise RuntimeError('FatSecret authorization is missing; import credentials or authorize first')
        else:
            if self.settings.token_file is None or not self.settings.token_file.exists():
                raise RuntimeError('FatSecret authorization is missing. Authorize the account first.')
            token = json.loads(self.settings.token_file.read_text(encoding='utf-8'))
        s = self.session(token)
        write_hint = ''
        if method != 'GET':
            read_tool = 'get_weights' if path == 'weight/v1' else 'get_diary'
            write_hint = f'. Write outcome may be unknown; read {read_tool} for the same date before retrying.'
        try:
            # No retry: a failed POST or DELETE may already have changed the diary.
            parameters = {**params, 'format': 'json'}
            if method == 'POST':
                response = s.post(BASE + path, data=parameters, timeout=30, allow_redirects=False)
            elif method == 'DELETE':
                response = s.delete(BASE + path, params=parameters, timeout=30, allow_redirects=False)
            else:
                response = s.get(BASE + path, params=parameters, timeout=30, allow_redirects=False)
            if response.status_code >= 300:
                raise RuntimeError(f'FatSecret HTTP {response.status_code}; check API permissions and authorization{write_hint}')
            try:
                payload = response.json()
            except ValueError:
                raise RuntimeError(f'FatSecret returned a non-JSON response{write_hint}') from None
            if 'error' in payload:
                error = payload['error']
                code = str(error.get('code')) if isinstance(error, dict) else ''
                if not code.isascii() or not code.isdecimal() or len(code) > 5:
                    code = 'unknown'
                raise RuntimeError(f'FatSecret API error {code}; consult official error codes{write_hint}')
            return payload
        except requests.RequestException:
            raise RuntimeError(f'FatSecret connection failed{write_hint}') from None
        finally:
            s.close()

    def request_authorization(self, callback: str) -> tuple[dict, str]:
        """Get a temporary grant. The URL is only for the browser redirect."""
        from .authorize import token_response
        with self.session(callback_uri=callback, signature_type='QUERY') as session:
            response = session.get('https://authentication.fatsecret.com/oauth/request_token',
                                   timeout=30, allow_redirects=False)
            request = token_response(response)
            if request.get('oauth_callback_confirmed') != 'true':
                raise ValueError('Callback was not confirmed')
            grant = {k: request[k] for k in ('oauth_token', 'oauth_token_secret')}
            url = session.authorization_url('https://authentication.fatsecret.com/oauth/authorize',
                                            request_token=grant['oauth_token'])
            return grant, url

    def exchange_authorization(self, grant: dict, verifier: str) -> dict:
        from .authorize import token_response
        with self.session(grant, verifier=verifier, signature_type='QUERY') as session:
            response = session.get('https://authentication.fatsecret.com/oauth/access_token',
                                   timeout=30, allow_redirects=False)
            result = token_response(response)
            return {k: result[k] for k in ('oauth_token', 'oauth_token_secret')}
