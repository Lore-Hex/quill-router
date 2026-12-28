"""Which subnet a machine or a gateway of infra/ has, however the configuration says it."""

import re
from typing import Any

from tests.terraform_eval import Infra, Resource

SUBNETS = "google_compute_subnetwork.default"


def given(thing: Resource, name: str, default: Any) -> Any:
    """What it says, or what the provider takes when it says nothing, or null."""
    value = thing.get(name) if name in thing.body.given else None
    return default if value is None else value


def _path(said: str) -> str:
    """A name, or a path without the address of the API that may stand before it."""
    return re.sub(r"^https://(www|compute)\.googleapis\.com/compute/v1/", "", said)


def is_the_network(infra: Infra, said: str) -> bool:
    """The project's one network, "default"."""
    return _path(said) in {"default", f"projects/{infra.local('gcp_project_id')}/global/networks/default"}


def subnet(infra: Infra, said: str, project: str, region: str) -> tuple[str, str, str]:
    """The project, the region and the name of a subnet that is said by a reference
    to one that is declared, by its path, or by its name alone, which is one of
    this project and region."""
    for declared in infra.of(SUBNETS).values():
        if said in (declared.get("self_link"), declared.get("id")):
            assert is_the_network(infra, declared.get("network"))
            return given(declared, "project", infra.local("gcp_project_id")), declared.get("region"), declared.get("name")
    path = re.fullmatch(r"projects/([^/]+)/regions/([^/]+)/subnetworks/([^/]+)", _path(said))
    if path is not None:
        return path[1], path[2], path[3]
    assert re.fullmatch(r"[a-z0-9-]+", said), said
    return project, region, said


def subnet_of(infra: Infra, machine: Resource) -> tuple[str, str, str]:
    """The one that its one interface is in. A network has one of its own name in
    each region, so it may say the network alone."""
    (nic,) = machine.blocks("network_interface")
    region = machine.get("zone").rsplit("-", 1)[0]
    project = given(machine, "project", infra.local("gcp_project_id"))
    # With a subnet given, the subnet says which network it is.
    network, said = given(nic, "network", None), given(nic, "subnetwork", None)
    assert network is not None or said is not None
    assert network is None or is_the_network(infra, network), network
    project = given(nic, "subnetwork_project", project)
    found = subnet(infra, "default" if said is None else said, project, region)
    assert found[0] == project, (found, project)
    return found
