"""
Verify the names exposed by a policy portfolio's parameter catalogue.
"""

import unittest

from solala.policies.portfolio import Portfolio
from solala.policies.standard_portfolio import CheapChargePolicy, ManualFixedLimitPolicy


class PolicyPortfolioTestCase(unittest.TestCase):
    """
    Exercise unqualified parameter names and duplicate-name validation.
    """

    def test_parameters_use_policy_parameter_names(self) -> None:
        # Expose the parameter under its original name even when the policy key contains punctuation.
        policy = ManualFixedLimitPolicy(35)
        portfolio = Portfolio({'MANUAL(FIXED_LIMIT)': policy})

        self.assertEqual(set(portfolio.parameters), {'fixed_limit_pct'})
        self.assertIs(portfolio.parameters['fixed_limit_pct'], policy.parameters['fixed_limit_pct'])

    def test_duplicate_parameter_names_across_policies_are_rejected(self) -> None:
        # Reject a parameter name used by two differently named policies in one portfolio.
        with self.assertRaisesRegex(ValueError, 'Duplicate parameter name: start_charge_price_threshold'):
            Portfolio({'CHEAP_CHARGE': CheapChargePolicy(10, 20), 'OTHER_CHARGE': CheapChargePolicy(15, 25)})
