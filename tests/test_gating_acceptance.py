"""Execute the scenarios that also generate the behavior documentation, each as a test method of one case, so
unittest and pytest both collect every one and a parallel runner spreads them across its workers."""
import unittest

from acceptance.catalog import SCENARIOS
from acceptance.runner import scenario_case

GatingScenarioTests = scenario_case(SCENARIOS)
assert unittest.TestLoader().getTestCaseNames(GatingScenarioTests), f"{GatingScenarioTests.__name__} has no test methods, as the catalog gave no runnable scenarios; implement at least one in tests/acceptance/catalog.py"
