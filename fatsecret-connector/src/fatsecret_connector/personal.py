"""Only the access server installs this request-local FatSecret context."""
from contextlib import contextmanager
from contextvars import ContextVar

from .client import FatSecretClient
from .config import WeightDefaults, profile_settings

SCOPE = 'eda:fatsecret'
_allowed = ContextVar('fatsecret_allowed', default=False)
_client = ContextVar[FatSecretClient | None]('fatsecret_client', default=None)


@contextmanager
def personal_access(allowed: bool):
    permission = _allowed.set(allowed)
    previous = _client.set(None)
    try:
        yield
    finally:
        _client.reset(previous)
        _allowed.reset(permission)


def current() -> FatSecretClient:
    if not _allowed.get():
        raise PermissionError('Missing eda:fatsecret permission. Reauthorize Eda.')
    client = _client.get()
    if client is None:
        from eda_state import fatsecret_profile
        state = fatsecret_profile()
        token = state.get('token')
        if not isinstance(token, dict) or not all(token.get(k) for k in ('oauth_token', 'oauth_token_secret')):
            raise RuntimeError('Connect your FatSecret account using fatsecret_status first')
        client = FatSecretClient(profile_settings(state), personal_token=token)
        _client.set(client)
    return client


class PersonalClient:
    """Stateless adapter. Only current() can hold an authenticated client."""

    def api(self, *args, **kwargs):
        return current().api(*args, **kwargs)

    def defaults(self) -> WeightDefaults:
        return current().settings.weight_defaults

    def status(self, connect_url: str) -> dict:
        if not _allowed.get():
            return {'authorized': False, 'required_scope': SCOPE}
        from eda_state import fatsecret_profile
        token = fatsecret_profile().get('token')
        if token is not None:
            return {'authorized': True, 'connected': True}
        return {'authorized': True, 'connected': False, 'connect_url': connect_url}
