"""
Group named policies and index their unqualified parameter names.
"""

from collections.abc import Iterator, Mapping
from types import MappingProxyType
from typing import Any

from solala.policies.parameters import Parameter
from solala.policies.policy import Policy


class Portfolio[P: Policy[Any]](Mapping[str, P]):
    """
    Expose named policies and a read-only catalogue of their parameters.
    """

    def __init__(self, policies: Mapping[str, P]) -> None:
        """
        Index parameters by their original names and reject duplicates across policies.

        Raises:
             ValueError: Any policies have duplicate parameter names.
        """
        self._policies: dict[str, P] = dict(policies)
        self._parameters: dict[str, Parameter] = {}
        for policy in self._policies.values():
            for name, parameter in policy.parameters.items():
                if name in self._parameters:
                    raise ValueError(f'Duplicate parameter name: {name}')
                self._parameters[name] = parameter

    @property
    def parameters(self) -> Mapping[str, Parameter]:
        """
        Return policy parameters indexed by their unqualified names.
        """
        return MappingProxyType(self._parameters)

    def __getitem__(self, key: str, /) -> P:
        """
        Look up a policy by name through the mapping interface.

        Raises:
            KeyError: The key does not name a policy in this portfolio.
        """
        return self._policies[key]

    def __len__(self) -> int:
        return len(self._policies)

    def __iter__(self) -> Iterator[str]:
        return iter(self._policies)
