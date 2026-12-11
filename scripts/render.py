import argparse
import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from string import Template

import yaml

from scripts.lib.context import ConfigurationError

WHOLE_PLACEHOLDER = re.compile(r"\$\{([_a-zA-Z][_a-zA-Z0-9]*)\}")


def render_manifest(template: str, values: Mapping[str, str | int]) -> str:
    """Substitute ``${NAME}`` in string scalars; a scalar that is exactly one placeholder of an int value becomes an int."""
    if not all(
        isinstance(key, str) and isinstance(value, (str, int)) and not isinstance(value, bool)
        for key, value in values.items()
    ):
        raise ConfigurationError("Template values must be strings or integers")

    def replace(node):
        if isinstance(node, str):
            whole = WHOLE_PLACEHOLDER.fullmatch(node)
            if whole and isinstance(values.get(whole.group(1)), int):
                return values[whole.group(1)]
            try:
                return Template(node).substitute(values)
            except (KeyError, ValueError) as error:
                raise ConfigurationError(f"Unresolved or invalid placeholder: {error}") from error
        if isinstance(node, list):
            return [replace(item) for item in node]
        if isinstance(node, dict):
            return {key: replace(value) for key, value in node.items()}
        return node

    documents = list(yaml.safe_load_all(template))
    if not documents or any(not isinstance(document, dict) for document in documents):
        raise ConfigurationError("Each manifest document must be an object")
    return yaml.safe_dump_all([replace(document) for document in documents], sort_keys=False)


def main() -> int:
    parser = argparse.ArgumentParser(description="Render YAML without shell evaluation")
    parser.add_argument("template", type=Path)
    parser.add_argument("--values", type=Path, required=True, help="JSON object of string or integer values")
    args = parser.parse_args()
    try:
        values = json.loads(args.values.read_text())
        if not isinstance(values, dict):
            raise ConfigurationError("Template values must be a JSON object")
        sys.stdout.write(render_manifest(args.template.read_text(), values))
    except (OSError, ConfigurationError, json.JSONDecodeError, yaml.YAMLError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
