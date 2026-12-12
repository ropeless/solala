"""
Provide the shared named logger used throughout Solala.
"""

import logging

from solala.constants import SOLALA_LOG_NAME

LOGGER: logging.Logger = logging.getLogger(SOLALA_LOG_NAME)


class Log:
    """
    Provide a narrow interface to the Solala logger, with a source prefix.
    """

    def __init__(self, source: str) -> None:
        """
        Args:
            source: Source prefix to use for each log message.
        """
        self._source: str = source

    def debug(self, message: str) -> None:
        """
        Log a debug message from the source package.

         Args:
            message: Diagnostic message to log.
        """
        LOGGER.debug(f'{self._source}{message}', stacklevel=2)

    def info(self, message: str) -> None:
        """
        Log an informational message from the source package.

        Args:
            message: Diagnostic message to log.
        """
        LOGGER.info(f'{self._source}{message}', stacklevel=2)

    def warn(self, message: str) -> None:
        """
        Log a warning from the source package.

        Args:
            message: Diagnostic message to log.
        """
        LOGGER.warning(f'{self._source}{message}', stacklevel=2)

    def error(self, message: str, *, exc_info: BaseException | None = None) -> None:
        """
        Log an error from the source package.

        Args:
            message: Diagnostic message to log.
            exc_info: Exception whose traceback accompanies the message.
        """
        LOGGER.error(f'{self._source}{message}', exc_info=exc_info, stacklevel=2)

    def exception(self, message: str) -> None:
        """
        Log an exception from the source package.
        Should only be used when handling an exception.

        Args:
            message: Diagnostic message to log.
        """
        LOGGER.exception(f'{self._source}{message}', stacklevel=2)
