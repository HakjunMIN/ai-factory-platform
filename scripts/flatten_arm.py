"""Flatten compiled Bicep (ARM languageVersion 2.0) for scanners that only read resource arrays."""

import argparse
import json
import sys
from pathlib import Path

DEPLOYMENT_TYPE = "Microsoft.Resources/deployments"
SCHEMA = "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#"


def _resources(template: dict) -> list[tuple[str, dict]]:
    items = template.get("resources", [])
    if isinstance(items, dict):
        return list(items.items())
    return [(resource.get("name", "nested"), resource) for resource in items]


def _collect(template: dict, name: str, found: list[tuple[str, dict]]) -> None:
    resources = []
    for key, resource in _resources(template):
        if resource.get("existing"):
            continue
        nested = resource.get("properties", {}).get("template")
        if resource.get("type") == DEPLOYMENT_TYPE and nested:
            _collect(nested, f"{name}-{key}", found)
            continue
        resources.append(resource)
    found.append(
        (
            name,
            {
                "$schema": SCHEMA,
                "contentVersion": "1.0.0.0",
                "parameters": template.get("parameters", {}),
                "variables": template.get("variables", {}),
                "resources": resources,
            },
        )
    )


def flatten_template(template: dict, output_dir: Path) -> list[Path]:
    found: list[tuple[str, dict]] = []
    _collect(template, "main", found)
    output_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for index, (name, flattened) in enumerate(found):
        safe_name = "".join(char if char.isalnum() or char in "-_" else "_" for char in name)
        path = output_dir / f"{index:03d}-{safe_name}.json"
        path.write_text(json.dumps(flattened, indent=2) + "\n")
        written.append(path)
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description="Write one scan-only ARM file per compiled deployment")
    parser.add_argument("template", type=Path, help="Compiled ARM JSON from az bicep build")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        template = json.loads(args.template.read_text())
    except (OSError, json.JSONDecodeError) as error:
        print(f"Cannot read compiled template: {error}", file=sys.stderr)
        return 2
    for path in flatten_template(template, args.output_dir):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
