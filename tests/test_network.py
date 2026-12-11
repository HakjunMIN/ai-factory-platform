import pytest

from scripts.lib.context import ConfigurationError
from scripts.lib.network import validate_network

VALID = {
    "vnetAddressPrefix": "10.40.0.0/16",
    "aksSubnetPrefix": "10.40.0.0/22",
    "privateEndpointSubnetPrefix": "10.40.4.0/24",
    "apimSubnetPrefix": "10.40.5.0/24",
    "podCidr": "192.168.0.0/16",
    "serviceCidr": "172.16.0.0/16",
    "dnsServiceIp": "172.16.0.10",
    "privateServingIp": "10.40.3.250",
}


def test_valid_layout_passes():
    validate_network(VALID)


@pytest.mark.parametrize("ip", ["10.40.0.3", "10.40.3.255", "10.40.4.10", "not-an-ip"])
def test_serving_ip_must_be_usable_in_aks_subnet(ip):
    with pytest.raises(ConfigurationError, match="privateServingIp"):
        validate_network({**VALID, "privateServingIp": ip})


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("privateEndpointSubnetPrefix", "10.40.3.0/24", "overlap"),
        ("apimSubnetPrefix", "10.41.5.0/24", "inside"),
        ("apimSubnetPrefix", "10.40.5.0/28", "/27"),
        ("serviceCidr", "10.40.128.0/17", "overlap"),
        ("dnsServiceIp", "172.17.0.10", "dnsServiceIp"),
    ],
)
def test_invalid_layout_is_rejected(key, value, message):
    with pytest.raises(ConfigurationError, match=message):
        validate_network({**VALID, key: value})
