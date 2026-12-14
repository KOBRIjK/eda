"""Explicit configuration loading; importing this module does not read secrets."""
from dataclasses import dataclass, field
import os
from pathlib import Path

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class WeightDefaults(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    goal_weight_kg: float | None = Field(default=None, gt=0, allow_inf_nan=False,
                                         strict=True, repr=False)
    current_height_cm: float | None = Field(default=None, gt=0, allow_inf_nan=False,
                                            strict=True, repr=False)


@dataclass(frozen=True)
class Settings:
    consumer_key: str = field(repr=False)
    consumer_secret: str = field(repr=False)
    token_file: Path | None
    weight_defaults: WeightDefaults = field(default_factory=WeightDefaults, repr=False)


def load_settings(config_dir: str | Path | None = None) -> Settings:
    directory = Path(config_dir or os.getenv('FATSECRET_CONFIG_DIR') or Path.cwd())
    directory = directory.expanduser().resolve()
    weight_defaults = WeightDefaults()
    if os.environ.get('EDA_DATABASE_URL'):
        from eda_state import load_state
        credentials = load_state('fatsecret_credentials') or {}
        values = {'FATSECRET_CONSUMER_KEY': credentials.get('consumer_key', ''),
                  'FATSECRET_CONSUMER_SECRET': credentials.get('consumer_secret', '')}
        stored_defaults = load_state('fatsecret_weight_defaults')
        try:
            weight_defaults = WeightDefaults.model_validate(
                {} if stored_defaults is None else stored_defaults)
        except ValidationError:
            raise RuntimeError('Invalid FatSecret weight defaults in connector_state') from None
    else:
        values = dotenv_values(directory / '.env')
    return Settings(
        consumer_key=os.getenv('FATSECRET_CONSUMER_KEY',
                               values.get('FATSECRET_CONSUMER_KEY') or ''),
        consumer_secret=os.getenv('FATSECRET_CONSUMER_SECRET',
                                  values.get('FATSECRET_CONSUMER_SECRET') or ''),
        token_file=directory / '.tokens.json',
        weight_defaults=weight_defaults,
    )


def profile_settings(state: dict) -> Settings:
    """Only application credentials and the current profile's defaults, never local files."""
    app = state.get('credentials')
    if not isinstance(app, dict) or not all(isinstance(app.get(k), str) and app[k]
                                           for k in ('consumer_key', 'consumer_secret')):
        raise RuntimeError('FatSecret application is not configured')
    try:
        defaults = WeightDefaults.model_validate(state.get('defaults') or {})
    except ValidationError:
        raise RuntimeError('Invalid personal weight settings') from None
    return Settings(app['consumer_key'], app['consumer_secret'], None, defaults)
