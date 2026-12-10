"""
Describe the database connection supplied by local configuration.
"""

from typing import Self

from pydantic import BaseModel, Field, model_validator

from solala.constants import DEFAULT_DB_HOST, DEFAULT_DB_PORT, DEFAULT_DB_NAME


class DatabaseConnection(BaseModel):
    """
    Configure PostgreSQL connection credentials, server details, and pool sizes.

    Attributes:
        role: Database username.
        password: Database password.
        host: Database server hostname or IP address.
        port: Database server port.
        database_name: Database name.
        min_pool_size: Minimum number of pooled connections.
        max_pool_size: Maximum number of pooled connections.
    """
    role: str
    password: str
    host: str = DEFAULT_DB_HOST
    port: int = DEFAULT_DB_PORT
    database_name: str = DEFAULT_DB_NAME
    min_pool_size: int = Field(default=2, ge=0)
    max_pool_size: int = Field(default=8, gt=0)

    @model_validator(mode='after')
    def _validate_pool_sizes(self) -> Self:
        if self.max_pool_size < self.min_pool_size:
            raise ValueError('max_pool_size must be at least min_pool_size')
        return self
