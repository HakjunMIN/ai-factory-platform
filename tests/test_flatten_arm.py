import json

from scripts.flatten_arm import flatten_template


def test_flatten_symbolic_nested_templates_to_resource_arrays(tmp_path):
    template = {
        "languageVersion": "2.0",
        "resources": {
            "network": {
                "type": "Microsoft.Resources/deployments",
                "name": "network",
                "properties": {
                    "template": {
                        "languageVersion": "2.0",
                        "resources": {
                            "vnet": {"type": "Microsoft.Network/virtualNetworks", "name": "vnet"},
                            "zone": {"existing": True, "type": "Microsoft.Network/privateDnsZones"},
                        },
                    }
                },
            }
        },
    }

    written = flatten_template(template, tmp_path)

    flattened = [json.loads(path.read_text()) for path in written]
    types = [resource["type"] for item in flattened for resource in item["resources"]]
    assert all(isinstance(item["resources"], list) for item in flattened)
    assert "languageVersion" not in json.dumps(flattened)
    assert "Microsoft.Network/virtualNetworks" in types
    assert "Microsoft.Network/privateDnsZones" not in types
