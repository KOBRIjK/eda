"""Verify sources before Docker filtering, then the files and imports in each image."""
import ast
from collections import Counter
from importlib import import_module
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
PACKAGES = {'pantry-mcp': 'pantry', 'meals-mcp': 'meals'}
HOST_ONLY = {'identity/test_templates.py', 'tests/check_mcp_compose.py', 'tests/check_mcp_http.py'}
BARE_MODULES = {'server', 'migrate', 'migrate_owner', 'nutrition', 'recipes', 'optimizer', 'cp_sat', 'backfill'}

# Exact imports across the UI boundary, between stores or back into MCP handlers.
# Remove entries with their callers. New domain code must not depend on these adapters.
TRANSITIONAL = {
    'shared/eda_access.py': ('website.backend.router.Website', 'website.backend.auth.LinkSettings',
                             'pantry.server', 'meals.server', 'fatsecret_connector.server.INSTRUCTIONS',
                             'fatsecret_connector.server.register_personal_tools'),
    'shared/eda_invites.py': ('website.backend.schema.enable_account', 'meals.server.ensure_meal_details'),
    'shared/eda_mcp_roles.py': ('pantry.server', 'meals.server'),
    'shared/eda_lavka.py': ('yandex_lavka_mcp.server.mcp', 'yandex_lavka_mcp.server.mcp'),
    'pantry-mcp/migrate_owner.py': ('meals.recipes',),
    'pantry-mcp/migrate.py': ('pantry.server',),
    'meals-mcp/backfill.py': ('meals.server',),
}


def imports(source, package):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = node.module or ''
            if node.level:
                # Only a relative import within a store can refer to its server.
                if not package:
                    continue
                prefix = f'{package}.{prefix}' if prefix else package
            for alias in node.names:
                yield f'{prefix}.{alias.name}'
        elif isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, 'attr', None) or getattr(func, 'id', None)
            if name == 'spec_from_file_location':
                yield name
            elif name in ('import_module', '__import__') and node.args and isinstance(node.args[0], ast.Constant):
                yield node.args[0].value


def restricted(path, source):
    root = path.partition('/')[0]
    package = PACKAGES.get(root, '')
    test = root == 'tests' or '/tests/' in path or Path(path).name.startswith('test_')
    for name in imports(source, package):
        target, _, member = name.partition('.')
        server = member.partition('.')[0] == 'server'
        if target in ('website', 'shared', 'spec_from_file_location'):
            yield name
        elif root != 'identity' and target in BARE_MODULES:
            yield name
        elif test:
            continue
        elif target in PACKAGES.values():
            if package and package != target:
                yield name
            elif server and not (package == target and path == f'{root}/server.py'):
                yield name
        elif root == 'shared' and server and target in ('fatsecret_connector', 'yandex_lavka_mcp'):
            yield name


def check_sources():
    # Docker cannot see a source accidentally left out of its context.
    roots = [*PACKAGES, 'shared', 'tests', 'identity', 'fatsecret-connector/src',
             'fatsecret-connector/tests', 'yandex-lavka-mcp/src', 'yandex-lavka-mcp/tests']
    paths = subprocess.check_output(['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard',
                                     '--', *roots], cwd=ROOT, encoding='utf-8').split('\0')
    rules = [s for s in (ROOT / '.dockerignore').read_text(encoding='utf-8').splitlines()
             if s and not s.startswith('#')]
    if rules[:1] != ['**'] or any(not s.startswith('!') or not (ROOT / s[1:]).is_file() for s in rules[1:]):
        sys.exit('Expected an exact .dockerignore allowlist')
    allowed = {rule[1:] for rule in rules[1:]}
    actual = Counter()
    for path in paths:
        if not path.endswith('.py') or path in HOST_ONLY:
            continue
        if path not in allowed:
            sys.exit(f'Missing from .dockerignore: {path}')
        actual.update((path, name) for name in restricted(path, (ROOT / path).read_bytes()))
    expected = Counter((path, name) for path, names in TRANSITIONAL.items() for name in names)
    if actual - expected:
        sys.exit(f'Forbidden imports: {list(actual - expected)}')
    if expected - actual:
        sys.exit(f'Remove obsolete transitional imports: {list(expected - actual)}')
    print('Package inputs and import boundaries: OK')


def files(directory):
    return {p.relative_to(directory) for p in directory.rglob('*') if p.is_file()}


def check_tree(directory, expected):
    actual = files(directory)
    if missing := expected - actual:
        sys.exit(f'Missing from {directory}: {sorted(map(str, missing))}')
    if actual - expected:
        sys.exit(f'Unexpected files in {directory}')


def check_image(stage):
    # ROOT is the read-only, filtered build context. It is not on sys.path.
    if stage == 'tests':
        expected = files(ROOT / 'tests')
        for src, dest in PACKAGES.items():
            expected.update(Path(dest) / p.name for p in (ROOT / src).glob('test_*.py'))
        for src, dest in [('fatsecret-connector', 'fatsecret'), ('yandex-lavka-mcp', 'lavka')]:
            expected.update(Path(dest) / 'tests' / p for p in files(ROOT / src / 'tests'))
        expected.update({Path('lavka/scripts/smoke.py'), Path('lavka/scripts/solve_captcha.py')})
        check_tree(Path('/tests'), expected)
        check_tree(Path('/contracts'), files(ROOT / 'contracts'))
    else:
        if stage == 'identity':
            expected = files(ROOT / 'identity') - {Path('test_identity.py')}
            expected.add(Path('eda_refresh.py'))
        else:
            expected = files(ROOT / 'shared')
            for src, dest in PACKAGES.items():
                expected.update(Path(dest) / p for p in files(ROOT / src) if not p.name.startswith('test_'))
        if any(p.name.startswith('test_') for p in expected):
            sys.exit('Test modules must stay outside /app')
        check_tree(Path('/app'), expected | {Path('requirements.txt')})
        for path in sorted(expected):
            if path.suffix == '.py':
                name = '.'.join(path.with_suffix('').parts).removesuffix('.__init__')
                if Path(import_module(name).__file__) != Path('/app') / path:
                    sys.exit(f'Wrong import location: {name}')
    print(f'{stage} package layout: OK')


if __name__ == '__main__':
    if len(sys.argv) == 1:
        check_sources()
    else:
        check_image(sys.argv[1])
