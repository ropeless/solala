"""
Provide the shared named logger used throughout Solala.
"""

import logging

SOLALA_LOG_NAME: str = 'solala'
LOGGER: logging.Logger = logging.getLogger(SOLALA_LOG_NAME)
