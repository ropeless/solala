"""
Test module discovery for the custom unittest runner.
"""

from unittest import TestCase
from unittest.mock import patch

from tests import all_tests
from tests.unittest_fixture import temporary_fixture_directory


class TestModuleDiscovery(TestCase):
    """
    Check which files are included in recursive test discovery.
    """

    def test_discovers_python_test_modules_only(self) -> None:
        """
        Include nested Python tests and ignore similarly named data files.
        """
        root = self.enterContext(temporary_fixture_directory())
        nested = root / 'nested'
        nested.mkdir()
        (nested / '__init__.py').touch()
        (nested / 'test_nested.py').touch()
        scratch = root / 'scratch'
        scratch.mkdir()
        (scratch / 'test_fixture.py').touch()
        (root / 'test_example.py').touch()
        (root / 'test_projects.xlsx').touch()
        (root / 'helpers.py').touch()

        with patch.dict(vars(all_tests), {'__file__': str(root / 'all_tests.py')}):
            self.assertCountEqual(
                all_tests.test_modules(),
                [f'{root.name}.test_example', f'{root.name}.nested.test_nested'],
            )
