"""Generate minimal form fixtures for public CI without access to eda-web."""
import sys
from pathlib import Path


if __name__ == '__main__':
    dest = Path(sys.argv[1]) / 'website/frontend/templates/identity'
    dest.mkdir(parents=True)
    for name, body in {
        'base': '',
        'register': '{% if registered %}/account/login{% elif email %}{{ email }} name="uid" value="{{ csrf }}"{% endif %}',
        'login': '{% for name in providers %}value="{{ name }}"{% endfor %} name="uid" value="{{ flow.csrf }}"',
        'consent': '{{ email }} {{ flow.client }} {{ flow.params.scopes|join(" ") }} name="uid" value="{{ flow.csrf }}" '
                   'value="{{ "continue" if resume else "allow" }}"',
        'unbound': '<code>{{ code }}</code>',
        'links': '{{ account.email if account }} {{ pending.email if pending }} {{ error }} {{ notice }} name="uid" value="{{ csrf }}"',
        'logout': 'name="uid" value="{{ csrf }}"',
        'done': 'done',
        'error': 'error',
    }.items():
        (dest / f'{name}.html').write_text(body, encoding='utf-8')
