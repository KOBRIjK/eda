"""Only explicitly mapped views can be rendered by the website."""
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from starlette.responses import HTMLResponse

FRONTEND = Path(__file__).resolve().parents[1] / 'frontend'
TEMPLATES = Environment(
    loader=FileSystemLoader(FRONTEND / 'templates'),
    autoescape=True,
    undefined=StrictUndefined,
)
VIEWS = {
    'login': 'login.html',
    'denied': 'login.html',
    'error': 'login.html',
    'home': 'home.html',
    'access': 'access.html',
    'stock': 'inventory.html',
    'meals': 'inventory.html',
    'fatsecret': 'fatsecret.html',
}


def render(view, status=200, **values):
    template = TEMPLATES.get_template(VIEWS[view])
    return HTMLResponse(template.render(view=view, **values), status_code=status)
