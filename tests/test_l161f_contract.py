# SPDX-License-Identifier: AGPL-3.0-only
"""The cross-cutting contract for the test part inventories.

The full planner suite keeps the same test; exposing that method here lets
packet prevalidation run this contract without running the entire suite.
"""
import unittest

from tests import test_l161f_plan as planner_tests


class PartInventoryContractTest(unittest.TestCase):
    test_always_list_sorted_and_known = planner_tests.MapTest.test_always_list_sorted_and_known
