"""
Describe and validate the values a writable register accepts.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

from solala.registers.types import ALL_REGISTER_TYPES, NUMERIC_REGISTER_TYPES, RegisterType, RegisterValue


@dataclass(frozen=True)
class RegisterConstraint:
    """
    Describe a write rule and test a proposed value against it.

    The description is suitable for display before a write operation.
    The predicate receives a value that has passed the register's type
    check and must return whether it is accepted without performing I/O
    or raising an exception.

    The supported types default to all register types.
    """

    description: str
    accepts: Callable[[RegisterValue], bool]
    supported_types: tuple[RegisterType, ...] = ALL_REGISTER_TYPES


@dataclass(frozen=True)
class EnumeratedRegisterConstraint(RegisterConstraint):
    """
    Expose allowed values and corresponding display labels in choice order.
    """

    values: tuple[RegisterValue, ...] = ()
    labels: tuple[str, ...] = ()


POSITIVE_INTEGER = RegisterConstraint(
    description='Positive integer',
    accepts=lambda value: cast(int | float, value) > 0 and _is_whole_number(value),
    supported_types=NUMERIC_REGISTER_TYPES,
)

NON_NEGATIVE_INTEGER = RegisterConstraint(
    description='Non-negative integer',
    accepts=lambda value: cast(int | float, value) >= 0 and _is_whole_number(value),
    supported_types=NUMERIC_REGISTER_TYPES,
)

NON_NEGATIVE_NUMBER = RegisterConstraint(
    description='Finite non-negative number',
    accepts=lambda value: 0 <= cast(int | float, value) < float('inf'),
    supported_types=NUMERIC_REGISTER_TYPES,
)

PERCENTAGE = RegisterConstraint(
    description='Percentage from 0 to 100 inclusive',
    accepts=lambda value: 0 <= cast(int | float, value) <= 100,
    supported_types=NUMERIC_REGISTER_TYPES,
)

SIGNED_PERCENTAGE = RegisterConstraint(
    description='Signed percentage from -100 to 100 inclusive',
    accepts=lambda value: -100 <= cast(int | float, value) <= 100,
    supported_types=NUMERIC_REGISTER_TYPES,
)


def enum_ints(*choices: int) -> EnumeratedRegisterConstraint:
    """
    Accept exactly one of the given integers.

    Raises:
        ValueError: If no choices are supplied.
    """
    if len(choices) == 0:
        raise ValueError('At least one integer choice is required')
    labels = tuple(str(choice) for choice in choices)
    return EnumeratedRegisterConstraint(
        description=f'Allowed integers: {', '.join(labels)}',
        accepts=lambda value: value in choices,
        supported_types=NUMERIC_REGISTER_TYPES,
        values=choices,
        labels=labels,
    )


def enum_ints_coded(choices: dict[str, int]) -> EnumeratedRegisterConstraint:
    """
    Accept an integer code from a snapshot of the supplied labels and codes.

    Raises:
        ValueError: If no choices are supplied.
    """
    labelled_codes = tuple(choices.items())
    if len(labelled_codes) == 0:
        raise ValueError('At least one integer choice is required')
    entries = ', '.join(f'{code} ({label})' for label, code in labelled_codes)
    labels = tuple(f'{code}: {label}' for label, code in labelled_codes)
    values = tuple(code for _, code in labelled_codes)
    codes = frozenset(values)
    return EnumeratedRegisterConstraint(
        description=f'Allowed integers: {entries}',
        accepts=lambda value: value in codes,
        supported_types=NUMERIC_REGISTER_TYPES,
        values=values,
        labels=labels,
    )


def enum_strings(*choices: str) -> EnumeratedRegisterConstraint:
    """
    Accept exactly one of the given case-sensitive string choices.

    Raises:
        ValueError: If no choices are supplied.
    """
    if len(choices) == 0:
        raise ValueError('At least one string choice is required')
    entries = ', '.join(repr(choice) for choice in choices)
    return EnumeratedRegisterConstraint(
        description=f'Allowed strings: {entries}',
        accepts=lambda value: value in choices,
        supported_types=(str,),
        values=choices,
        labels=choices,
    )


def _is_whole_number(value: RegisterValue) -> bool:
    return cast(int | float, value) % 1 == 0
