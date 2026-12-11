"""Applies the unified model API policy rendered from the model catalog.

Run it after every Bicep deployment and after every catalog change: Bicep creates the API without a policy, so
until this runs the API answers no model request. Published models must have a backend in this deployment.
"""

import argparse
import sys
from pathlib import Path

from scripts.lib.apim import apply_policy, check_published, load_auth, render_policy
from scripts.lib.context import ConfigurationError, load_context, load_models


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Render the model API policy from the catalog and apply it to APIM",
        epilog="Exit codes: 0 applied (or printed with --dry-run), 1 Azure call failed, 2 configuration error.",
    )
    parser.add_argument("--context", type=Path, required=True, help="ARM outputs of the main deployment")
    parser.add_argument("--models", type=Path, default=Path("config/models.json"))
    parser.add_argument("--auth", type=Path, default=Path("config/api-auth.json"))
    parser.add_argument("--dry-run", action="store_true", help="print the policy XML without calling Azure")
    args = parser.parse_args()
    try:
        context = load_context(args.context)
        models = load_models(args.models)
        auth = load_auth(args.auth, context)
        check_published(models, context)
        policy = render_policy(models, auth)
    except (ConfigurationError, OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if args.dry_run:
        print(policy)
        return 0
    try:
        apply_policy(context, policy)
    except RuntimeError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    published = [model["alias"] for model in models if model["published"]]
    print(f"applied model API policy to {context.apimName}: {', '.join(published) or 'no published models'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
