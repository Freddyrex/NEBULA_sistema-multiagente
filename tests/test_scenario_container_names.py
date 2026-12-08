from nebula.utils import (
    scenario_docker_network_name,
    scenario_docker_participant_name,
    scenario_docker_participant_prefix,
)


def test_scenario_docker_resources_are_isolated_per_scenario():
    network_a = scenario_docker_network_name("controller", "ADMIN", "nebula_DFL_a")
    network_b = scenario_docker_network_name("controller", "ADMIN", "nebula_CFL_b")
    node_a = scenario_docker_participant_name("controller", "ADMIN", "nebula_DFL_a", 0)
    node_b = scenario_docker_participant_name("controller", "ADMIN", "nebula_CFL_b", 0)

    assert network_a != network_b
    assert node_a != node_b
    assert node_a.startswith(scenario_docker_participant_prefix("controller", "ADMIN", "nebula_DFL_a"))


def test_resource_names_normalize_case_and_unsafe_components_consistently():
    network = scenario_docker_network_name("controller", "ADMIN", "nebula / DFL")
    prefix = scenario_docker_participant_prefix("controller", "admin", "nebula / DFL")

    assert network == "controller_admin-nebula-net-scenario-nebula___DFL"
    assert prefix == "controller_admin-scenario-nebula___DFL-participant"
