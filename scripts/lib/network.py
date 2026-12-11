import ipaddress
from collections.abc import Mapping
from itertools import combinations

from scripts.lib.context import ConfigurationError

SUBNETS = ("aksSubnetPrefix", "privateEndpointSubnetPrefix", "apimSubnetPrefix")
CLUSTER_RANGES = ("podCidr", "serviceCidr")


def _network(values: Mapping[str, str], key: str) -> ipaddress.IPv4Network:
    try:
        return ipaddress.IPv4Network(values[key], strict=True)
    except (KeyError, ValueError) as error:
        raise ConfigurationError(f"{key} must be an IPv4 CIDR: {error}") from error


def _address(values: Mapping[str, str], key: str) -> ipaddress.IPv4Address:
    try:
        return ipaddress.IPv4Address(values[key])
    except (KeyError, ValueError) as error:
        raise ConfigurationError(f"{key} must be an IPv4 address: {error}") from error


def validate_network(values: Mapping[str, str]) -> None:
    vnet = _network(values, "vnetAddressPrefix")
    subnets = {key: _network(values, key) for key in SUBNETS}
    for key, subnet in subnets.items():
        if not subnet.subnet_of(vnet):
            raise ConfigurationError(f"{key} must be inside vnetAddressPrefix")
    for (left, a), (right, b) in combinations(subnets.items(), 2):
        if a.overlaps(b):
            raise ConfigurationError(f"{left} and {right} overlap")
    if subnets["apimSubnetPrefix"].prefixlen > 27:
        raise ConfigurationError("apimSubnetPrefix must be /27 or larger")

    cluster = {key: _network(values, key) for key in CLUSTER_RANGES}
    for key, network in cluster.items():
        if network.overlaps(vnet):
            raise ConfigurationError(f"{key} must not overlap vnetAddressPrefix")
    if cluster["podCidr"].overlaps(cluster["serviceCidr"]):
        raise ConfigurationError("podCidr and serviceCidr overlap")

    dns = _address(values, "dnsServiceIp")
    if dns not in cluster["serviceCidr"] or dns == cluster["serviceCidr"].network_address:
        raise ConfigurationError("dnsServiceIp must be a usable address in serviceCidr")

    # Azure reserves the first four addresses and the last address of every subnet.
    aks = subnets["aksSubnetPrefix"]
    serving = _address(values, "privateServingIp")
    first_usable = aks.network_address + 4
    if not first_usable <= serving < aks.broadcast_address:
        raise ConfigurationError("privateServingIp must be a usable address in aksSubnetPrefix")
