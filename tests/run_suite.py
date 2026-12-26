"""Run one directory per process and fail if a new test file never runs a test."""
from pathlib import Path
import sys

import pytest


class ExecutedModules:
    def __init__(self, paths):
        self.pending = set(paths)

    def pytest_runtest_makereport(self, item, call):
        if call.when == 'call' and call.excinfo is None:
            self.pending.discard(item.path)


if __name__ == '__main__':
    directory = Path(sys.argv[1]).resolve()
    paths = sorted(set(directory.glob('test_*.py')) - {Path('/tests/test_stack.py')})
    if not paths:
        sys.exit(f'No test modules in {directory}')
    modules = ExecutedModules(paths)
    result = pytest.main(['-q', '-p', 'no:cacheprovider', '--tb=short', *map(str, paths)],
                         plugins=[modules])
    if result:
        sys.exit(result)
    if modules.pending:
        sys.exit(f'No passing tests in {sorted(map(str, modules.pending))}')
    print(f'{directory}: executed tests from {", ".join(p.name for p in paths)}: OK')
