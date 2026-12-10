"""
Verify typed and enumerated register value constraints.
"""

import unittest

from solala.registers.register import WritableRegister
from solala.registers.register_constraint import (
    NON_NEGATIVE_INTEGER, NON_NEGATIVE_NUMBER, PERCENTAGE, POSITIVE_INTEGER, SIGNED_PERCENTAGE,
    EnumeratedRegisterConstraint, RegisterConstraint, enum_ints, enum_ints_coded, enum_strings,
)
from solala.registers.types import ALL_REGISTER_TYPES, RegisterValue


class _WritableRegister(WritableRegister):
    async def get(self) -> RegisterValue:
        raise NotImplementedError()

    async def _set(self, value: RegisterValue) -> None:
        pass


class RegisterConstraintTestCase(unittest.TestCase):
    def test_enum_factories_expose_ordered_values_and_labels(self) -> None:
        integers = enum_ints(3, 1)
        self.assertEqual(integers.description, 'Allowed integers: 3, 1')
        choices = {'Off': 0, 'On': 1}
        coded = enum_ints_coded(choices)
        choices['Later'] = 2
        for constraint, values, labels in (
            (integers, (3, 1), ('3', '1')),
            (coded, (0, 1), ('0: Off', '1: On')),
            (enum_strings('auto', 'manual'), ('auto', 'manual'), ('auto', 'manual')),
        ):
            with self.subTest(description=constraint.description):
                self.assertIsInstance(constraint, EnumeratedRegisterConstraint)
                self.assertEqual(constraint.values, values)
                self.assertEqual(constraint.labels, labels)
                self.assertTrue(all(constraint.accepts(value) for value in values))
        self.assertFalse(coded.accepts(2))

    def test_register_accepts_at_most_one_enumerated_constraint(self) -> None:
        enumeration = enum_ints(1, 2)
        constraints = (enumeration, PERCENTAGE)
        register = _WritableRegister(int, constraints=iter(constraints))
        self.assertEqual(register.constraints, constraints)

        with self.assertRaisesRegex(ValueError, 'at most one enumerated constraint'):
            _WritableRegister(int, constraints=iter((*constraints, enum_ints_coded({'On': 1}))))

    def test_standard_constraints_support_only_compatible_register_types(self) -> None:
        numeric_constraints = (
            NON_NEGATIVE_INTEGER, NON_NEGATIVE_NUMBER, PERCENTAGE, POSITIVE_INTEGER, SIGNED_PERCENTAGE,
            enum_ints(1), enum_ints_coded({'enabled': 1}),
        )
        for constraint in (*numeric_constraints, enum_strings('enabled')):
            compatible_types = (int, float) if constraint in numeric_constraints else (str,)
            for register_type in (int, float, str, bool):
                with self.subTest(constraint=constraint.description, register_type=register_type):
                    if register_type in compatible_types:
                        register = _WritableRegister(register_type, constraints=(constraint,))
                        self.assertEqual(register.constraints, (constraint,))
                    else:
                        with self.assertRaisesRegex(TypeError, f'{register_type.__name__} registers'):
                            _WritableRegister(register_type, constraints=(constraint,))

    def test_custom_constraint_can_omit_supported_types(self) -> None:
        constraint = RegisterConstraint('Custom rule', lambda value: True)
        self.assertEqual(constraint.supported_types, ALL_REGISTER_TYPES)
        for register_type in ALL_REGISTER_TYPES:
            with self.subTest(register_type=register_type):
                register = _WritableRegister(register_type, constraints=(constraint,))
                self.assertEqual(register.constraints, (constraint,))

    def test_empty_supported_types_rejects_every_register_type(self) -> None:
        constraint = RegisterConstraint('Custom rule', lambda value: True, supported_types=())
        for register_type in ALL_REGISTER_TYPES:
            with self.subTest(register_type=register_type):
                with self.assertRaises(TypeError):
                    _WritableRegister(register_type, constraints=(constraint,))

    def test_integer_constraints_accept_whole_number_floats(self) -> None:
        for constraint in (POSITIVE_INTEGER, NON_NEGATIVE_INTEGER):
            with self.subTest(constraint=constraint.description):
                self.assertTrue(constraint.accepts(2.0))
                self.assertFalse(constraint.accepts(2.5))
                self.assertFalse(constraint.accepts(-1.0))
                self.assertFalse(constraint.accepts(float('inf')))
                self.assertFalse(constraint.accepts(float('nan')))

        self.assertFalse(POSITIVE_INTEGER.accepts(0.0))
        self.assertTrue(NON_NEGATIVE_INTEGER.accepts(0.0))
