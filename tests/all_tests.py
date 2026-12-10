#!/usr/bin/env python

"""
Discover and run the project test suite, including modules with custom suites.
"""

import sys
from pathlib import Path
from collections.abc import Iterator
from unittest import TextTestRunner

from tests.unittest_fixture import make_suit

TEST_VERBOSITY: int = 2
NUMBER_OF_RUNS: int = 1


def find_test_modules() -> list[str]:
    """
    Find test modules in this folder and its test subpackages.
    """
    root = Path(__file__).parent
    modules = list(_find_test_modules_r(root.name, root))
    return modules


def _find_test_modules_r(prefix: str, folder: Path) -> Iterator[str]:
    """
    Discover tests recursively through Python packages.
    """
    for file in folder.iterdir():
        if file.name.startswith('test_') and file.suffix == '.py' and file.is_file():
            yield f'{prefix}.{file.stem}'
        elif not file.name.startswith('_') and (file / '__init__.py').is_file():
            yield from _find_test_modules_r(f'{prefix}.{file.name}', file)


def main() -> int:
    """
    Run the discovered tests and return the process exit code.
    """

    if NUMBER_OF_RUNS < 0:
        raise ValueError(f'Number of runs cannot be negative: {NUMBER_OF_RUNS}')

    test_modules_to_run = find_test_modules()
    results = []

    for _ in range(NUMBER_OF_RUNS):
        suite = make_suit(test_modules_to_run)
        result = TextTestRunner(verbosity=TEST_VERBOSITY).run(suite)
        results.append(result)

    if NUMBER_OF_RUNS > 1:
        sys.stderr.flush()
        print()
        print('=' * 70)
        for result in results:
            print(f'Ran {result.testsRun} tests, errors: {len(result.errors)}, failures: {len(result.failures)}')

    return int(any(not result.wasSuccessful() for result in results))


if __name__ == '__main__':
    raise SystemExit(main())
