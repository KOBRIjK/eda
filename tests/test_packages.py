"""Exercise the image and import guards, including failures hidden by a normal build."""
import runpy
from pathlib import Path
from unittest.mock import patch

import pytest

from check_packages import check_tree, restricted
from meals import backfill, server as meals
from pantry import migrate, server as pantry


@pytest.mark.parametrize('service,command', [(pantry, migrate), (meals, backfill)])
def test_file_entry_uses_package_state(service, command, monkeypatch):
    assert command.server is service
    monkeypatch.setenv('MCP_TRANSPORT', 'stdio')
    with patch('psycopg.connect', side_effect=AssertionError('unexpected connection')), \
            patch.object(service, 'initialize') as initialize, patch.object(service.mcp, 'run') as run, \
            pytest.raises(SystemExit) as result:
        runpy.run_path(service.__file__, run_name='__main__')
    assert result.value.code is None
    initialize.assert_called_once_with()
    run.assert_called_once_with(transport='stdio')


def test_missing_module_and_unexpected_file_fail_build(tmp_path):
    path = Path('pantry/example.py')
    with pytest.raises(SystemExit, match='example.py'):
        check_tree(tmp_path, {path})
    (tmp_path / 'unused.py').touch()
    with pytest.raises(SystemExit, match='Unexpected files'):
        check_tree(tmp_path, set())


@pytest.mark.parametrize('source', [
    'def f():\n    from website.backend import example as other',
    'import os, website as site',
    'from pantry import server as stock',
    'from meals.server import save_meals',
    'import server',
    'from shared import eda_users',
    'importlib.util.spec_from_file_location("alias", "/app/pantry/server.py")',
    'importlib.import_module("website.backend")',
])
def test_new_adapter_import_is_detected(source):
    assert list(restricted('shared/example.py', source))


def test_relative_imports_are_not_bare_imports():
    assert not list(restricted('fatsecret-connector/src/fatsecret_connector/__main__.py',
                               'from .server import create_server'))
    assert not list(restricted('meals-mcp/example.py', 'from . import nutrition'))
    assert list(restricted('pantry-mcp/example.py', 'from . import server')) == ['pantry.server']
