"""
Resolve register types and validate reported or requested values.
"""

from collections.abc import Mapping

type RegisterValue = str | int | float | bool
type RegisterType = type[str] | type[int] | type[float] | type[bool]

ALL_REGISTER_TYPES: tuple[RegisterType, ...] = (str, int, float, bool)
NUMERIC_REGISTER_TYPES: tuple[RegisterType, ...] = (int, float)


def check_type(t: object) -> RegisterType:
    """
    Validate that a type is an allowed RegisterType.

    Args:
        t: The type to check.

    Returns:
        The register type, cast to RegisterType.

    Raises:
        TypeError: If the type is not a valid register type.
    """
    if t is str:
        return str
    if t is int:
        return int
    if t is float:
        return float
    if t is bool:
        return bool
    raise TypeError(f'not a valid register type: {t!r}')


def register_type_from_sample(value: object) -> RegisterType:
    """
    Infer a register type for telemetry with no declared field type.

    Use float for numeric samples so subsequent reads can return integers
    or floats. Boolean and string samples retain their own types.
    """
    register_type = check_type(type(value))
    if register_type in NUMERIC_REGISTER_TYPES:
        return float
    return register_type


def resolve_register_type(
        register_name: str,
        sample_value: object,
        lookup_table: Mapping[str, RegisterType],
) -> RegisterType:
    """
    Use the published type when present, otherwise infer it from the sample.

    The published type takes precedence even if the sample is incompatible.
    The register checks compatibility when reading the value.
    """
    register_type = lookup_table.get(register_name)
    if register_type is None:
        return register_type_from_sample(sample_value)
    return register_type


def check_value(v: object) -> RegisterValue:
    """
    Validate that a value is an allowed RegisterValue.

    Args:
        v: The value to check.

    Returns:
        The value, cast to RegisterValue.

    Raises:
        TypeError: If the value has an unsupported type.
    """
    if isinstance(v, (str, int, float, bool)):
        return v
    else:
        raise TypeError(f'not a valid register type: {type(v)}')


def value_okay(value: RegisterValue, register_type: RegisterType) -> bool:
    """
    Check whether the value is acceptable for the given register type.

    Boolean values are accepted only by boolean registers. Floating-point
    registers also accept integer values.

    Args:
        value: The value to check.
        register_type: The register type to check against.

    Returns:
        True if the value is acceptable for the given register type, False otherwise.
    """
    if isinstance(value, bool):
        return register_type is bool
    if isinstance(value, register_type):
        return True
    if type(value) is int and register_type is float:
        return True
    return False
