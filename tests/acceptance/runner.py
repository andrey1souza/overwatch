"""Run implemented scenarios through the existing unittest framework, each as a test method of one case, so
unittest and pytest both collect them."""
from collections.abc import Callable
import re
import unittest

from .dsl import CatalogError, Scenario
from .world import AcceptanceWorld


class ScenarioCase(AcceptanceWorld):
    """Implemented scenarios as a unittest case: the catalog builds Scenario values, scenario_case makes a subclass
    of this case with a test method for each, and run_scenario drives its steps against the AcceptanceWorld fixture
    that setUp prepares. This base class has no test method and runs nothing itself."""

    def run_scenario(self, scenario: Scenario) -> None:
        """Runs each step of scenario against this case's world, each of which must have an action."""
        missing = [step.text for step in scenario.steps if not callable(step.action)]
        assert scenario.steps, f"{scenario.title!r} has no steps; add Given, When and Then steps in tests/acceptance/catalog.py"
        assert not missing, f"{scenario.title!r} has steps with no action: {missing}; give each one in tests/acceptance/catalog.py"
        scenario.execute(self)


def method_name(scenario: Scenario) -> str:
    """The name of the test method for scenario: the words of its title, lower case, joined by underscores."""
    words = re.findall(r"[A-Za-z0-9]+", scenario.title)
    assert words, f"scenario title {scenario.title!r} has no letters or digits to name its test after"
    name = "test_" + "_".join(word.lower() for word in words)
    assert name.isidentifier(), f"scenario {scenario.title!r} named its test {name!r}, which is no identifier"
    return name


def scenario_test(scenario: Scenario) -> Callable[[ScenarioCase], None]:
    """The test method running scenario, documented by its title, which unittest prints as the test's description."""
    assert scenario.title and "\n" not in scenario.title, f"scenario title {scenario.title!r} must be one line unittest can print"

    def runs_its_steps(case: ScenarioCase) -> None:
        case.run_scenario(scenario)

    runs_its_steps.__doc__ = scenario.title
    assert runs_its_steps.__doc__ == scenario.title, f"the test of {scenario.title!r} is documented as {runs_its_steps.__doc__!r}"
    return runs_its_steps


def scenario_case(scenarios: tuple[Scenario, ...]) -> type[ScenarioCase]:
    """Validates the whole catalog, then returns a test case with a test method for each implemented scenario."""
    if not scenarios:
        raise CatalogError("No acceptance scenarios given; pass SCENARIOS from tests/acceptance/catalog.py")
    for scenario in scenarios:
        scenario.validate()
    titles = [scenario.title for scenario in scenarios]
    if len(titles) != len(set(titles)):
        repeated = sorted({title for title in titles if titles.count(title) > 1})
        raise CatalogError(f"Acceptance scenario titles must be unique; rename the repeated ones in tests/acceptance/catalog.py: {repeated}")
    implemented = [scenario for scenario in scenarios if scenario.status == "implemented"]
    empty = [scenario.title for scenario in implemented if not scenario.steps]
    assert not empty, f"implemented scenarios {empty} have no steps, so they would pass without checking anything"
    methods = {method_name(scenario): scenario_test(scenario) for scenario in implemented}
    assert len(methods) == len(implemented), f"scenario titles {sorted(methods)} name two tests alike; reword one in tests/acceptance/catalog.py"
    return type("ScenarioTests", (ScenarioCase,), methods)


def scenario_suite(scenarios: tuple[Scenario, ...]) -> unittest.TestSuite:
    """Validates the whole catalog, then returns a unittest suite of its implemented scenarios."""
    suite = unittest.TestLoader().loadTestsFromTestCase(scenario_case(scenarios))
    implemented = sum(scenario.status == "implemented" for scenario in scenarios)
    assert suite.countTestCases() == implemented, f"suite runs {suite.countTestCases()} cases for {implemented} implemented scenarios; scenario_case must make one for each"
    return suite
