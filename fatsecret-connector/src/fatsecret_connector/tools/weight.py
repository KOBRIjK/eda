"""Weight history and validated, single-request weigh-ins."""
from collections.abc import Callable
import math
import re
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from ..client import FatSecretClient, days
from ..config import WeightDefaults
from . import READ, UPDATE

Measurement = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]


def weight_day(date: str) -> int:
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', date):
        raise ValueError('Explicit local date YYYY-MM-DD required')
    return days(date)


class WeightTools:
    def __init__(self, client: FatSecretClient, defaults: WeightDefaults | Callable[[], WeightDefaults] | None = None):
        self.client = client
        self.defaults = defaults if defaults is not None else WeightDefaults()

    def get_weights(self, date: str) -> dict:
        """Read weight history for the month containing explicit local date YYYY-MM-DD.

        After an uncertain update_weight result, check the selected day here before
        deciding whether to write again. Days without a recorded weight are omitted.
        """
        return self.client.api('weight/month/v2', {'date': weight_day(date)})

    def update_weight(self, date: str, current_weight_kg: Measurement,
                      comment: str | None = None, goal_weight_kg: Measurement | None = None,
                      current_height_cm: Measurement | None = None) -> dict:
        """Record or replace weight for explicit local date YYYY-MM-DD, only on user request.

        Weight is in kilograms; height is in centimetres. The first weigh-in requires
        goal_weight_kg and current_height_cm. Omitted or null values use configured
        defaults; explicit values override them for this call without changing defaults.
        Ask the user if required values have no configured default; never guess. Height
        can only be set on the first weigh-in; goal_weight_kg changes the profile goal.
        FatSecret restricts dates (errors 205/206); never substitute another date.
        Send ONE write without automatic retries. After any error, the result may be
        unknown: call get_weights for this date before deciding whether to retry.
        """
        defaults = self.defaults() if callable(self.defaults) else self.defaults
        if goal_weight_kg is None:
            goal_weight_kg = defaults.goal_weight_kg
        if current_height_cm is None:
            current_height_cm = defaults.current_height_cm
        params = {'date': weight_day(date)}
        for name, value in (('current_weight_kg', current_weight_kg),
                            ('goal_weight_kg', goal_weight_kg),
                            ('current_height_cm', current_height_cm)):
            if value is None and name != 'current_weight_kg':
                continue
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value <= 0):
                raise ValueError(f'Positive finite {name} required')
            params[name] = str(value)
        if comment is not None:
            params['comment'] = comment
        return self.client.api('weight/v1', params, write=True)


def register_tools(server: FastMCP, client: FatSecretClient,
                   defaults: WeightDefaults | Callable[[], WeightDefaults] | None = None):
    tools = WeightTools(client, defaults)
    server.add_tool(tools.get_weights, annotations=READ)
    server.add_tool(tools.update_weight, annotations=UPDATE)
