"""
Read and write the current version of the JSON settings document.
"""

from pathlib import Path

from solala.logger import LOGGER
from solala.settings.models import Settings


def load_settings(path: Path) -> Settings | None:
    """
    Recall Solala settings from the current flat JSON file.

    Return None for a read or validation failure so startup can choose a
    fallback source. Log only the exception type because validation messages
    may contain credentials from connection settings.
    """
    try:
        return Settings.model_validate_json(path.read_bytes())
    except (OSError, ValueError) as error:
        LOGGER.error(f'Error loading settings ({type(error).__name__})')
        return None


def encode_settings(settings: Settings) -> bytes:
    """
    Encode a settings snapshot as flat UTF-8 JSON.
    """
    return f'{settings.model_dump_json()}\n'.encode('utf-8')
