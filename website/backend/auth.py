"""PKCE sign-in shared by the account and FatSecret linking flows."""
import base64
import hashlib
import json
import secrets
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

import httpx
from cryptography.fernet import Fernet
from starlette.responses import RedirectResponse

TTL = 600


@dataclass(frozen=True)
class LinkSettings:
    client_id: str
    authorize_url: str
    token_url: str

    def validate(self, issuer):
        from eda_invites import https_url
        if not self.client_id.strip():
            raise ValueError('Browser client ID required')
        for endpoint in (self.authorize_url, self.token_url):
            if urlsplit(https_url(endpoint)).netloc != urlsplit(issuer).netloc:
                raise ValueError('Browser login endpoints must belong to the configured issuer')


def single(request, name):
    values = request.query_params.getlist(name)
    if len(values) != 1 or not values[0] or len(values[0]) > 4096:
        raise ValueError('Invalid callback')
    return values[0]


class BrowserLogin:
    callback: str
    cookie: str

    def __init__(self, access, settings: LinkSettings):
        settings.validate(access.settings.issuer)
        self.access = access
        self.settings = settings
        self.cipher = Fernet(Fernet.generate_key())

    def redirect(self, url, **session):
        sealed = self.cipher.encrypt(json.dumps(session).encode()).decode()
        if len(sealed) > 3700:
            raise ValueError('Invalid session size')
        response = RedirectResponse(url, status_code=303)
        response.set_cookie(self.cookie, sealed, secure=True, httponly=True, samesite='lax',
                            max_age=TTL, path='/')
        return response

    def start(self):
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        params = dict(response_type='code', client_id=self.settings.client_id,
                      redirect_uri=self.access.origin + self.callback, resource=self.access.settings.resource,
                      scope=' '.join(self.access.scopes), state=state,
                      code_challenge=challenge, code_challenge_method='S256')
        return self.redirect(self.settings.authorize_url + '?' + urlencode(params),
                             stage=self.callback, state=state, verifier=verifier)

    def exchange(self, request, session):
        if not secrets.compare_digest(single(request, 'state'), session['state']):
            raise PermissionError
        if 'iss' in request.query_params and single(request, 'iss') != self.access.settings.issuer:
            raise PermissionError
        response = httpx.post(self.settings.token_url, timeout=10, follow_redirects=False, data={
            'grant_type': 'authorization_code', 'client_id': self.settings.client_id,
            'redirect_uri': self.access.origin + self.callback, 'code': single(request, 'code'),
            'code_verifier': session['verifier'], 'resource': self.access.settings.resource})
        response.raise_for_status()
        return self.access.verify(response.json()['access_token'],
                                  browser_client=self.settings.client_id, with_expiry=True)
