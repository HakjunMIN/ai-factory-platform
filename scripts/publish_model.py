"""Publishes one model alias on the unified model API after checking that its backend serves it.

AKS aliases are published at one export revision (EXPORT_ID): the RayService must be ready and its active GPU
workers must all serve that revision. Foundry aliases need the deployment to have provisioned. The catalog is
saved only after APIM accepted the new policy, so any failure keeps the previous catalog and policy.
"""

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import urlparse

from scripts.lib.apim import apply_policy, check_published, load_auth, render_policy, run_az
from scripts.lib.context import (
    BackendReadiness,
    ConfigurationError,
    DeploymentContext,
    ModelEntry,
    load_context,
    load_models,
    require_backend,
)
from scripts.status import collect_serving, describe_serving, run_kubectl

Observe = Callable[[ModelEntry], BackendReadiness]
Apply = Callable[[DeploymentContext, str], None]


class PublicationError(Exception):
    """The backend does not serve what the catalog entry would publish."""


def assert_publishable(entry: ModelEntry, observed: BackendReadiness) -> None:
    alias = entry["alias"]
    if not observed["ready"]:
        raise PublicationError(f"{alias}: backend is not ready")
    if observed["backendModel"] != entry["backendModel"]:
        raise PublicationError(f"{alias}: backend serves {observed['backendModel']!r}, catalog expects {entry['backendModel']!r}")
    if entry["backend"] == "aks" and not entry["artifactRevision"]:
        raise PublicationError(f"{alias}: an AKS model is published at one artifactRevision")
    if observed["artifactRevision"] != entry["artifactRevision"]:
        raise PublicationError(
            f"{alias}: backend serves revision {observed['artifactRevision']!r}, requested {entry['artifactRevision']!r}"
        )


def observe_foundry(context: DeploymentContext, deployment: str, *, az=run_az) -> BackendReadiness:
    # foundry.bicep sets customSubDomainName to the account name, so the endpoint host's first label is the account.
    account = (urlparse(context.foundryEndpoint).hostname or "").split(".")[0]
    result = az(
        [
            "cognitiveservices", "account", "deployment", "show",
            "--name", account,
            "--resource-group", context.resourceGroup,
            "--deployment-name", deployment,
            "--output", "json",
        ]
    )
    body = json.loads(result.stdout)
    if not isinstance(body, dict):
        raise RuntimeError(f"unexpected az output for Foundry deployment {deployment}")
    state = (body.get("properties") or {}).get("provisioningState")
    return BackendReadiness(ready=state == "Succeeded", backendModel=body.get("name", ""), artifactRevision=None)


def publish(
    catalog: Path,
    alias: str,
    revision: str | None,
    context: DeploymentContext,
    auth: Mapping,
    observe: Observe,
    apply: Apply = apply_policy,
) -> list[ModelEntry]:
    """Publishes `alias` and returns the saved catalog; on any error the catalog file is unchanged."""
    document = json.loads(catalog.read_text())
    models = load_models(catalog)
    index = next((position for position, model in enumerate(models) if model["alias"] == alias), None)
    if index is None:
        raise ConfigurationError(f"{alias}: not in {catalog}")
    entry = models[index]
    if entry["backend"] == "aks" and not revision:
        raise ConfigurationError(f"{alias}: AKS models need --revision with the EXPORT_ID that RayService serves")
    if entry["backend"] == "foundry" and revision:
        raise ConfigurationError(f"{alias}: Foundry models have no artifact revision; omit --revision")
    require_backend(context, entry["backend"])
    candidate = ModelEntry(**{**entry, "published": True, "artifactRevision": revision})
    updated = [candidate if position == index else model for position, model in enumerate(models)]
    check_published(updated, context)
    policy = render_policy(updated, auth)

    assert_publishable(candidate, observe(candidate))

    document["models"][index] = {**document["models"][index], "published": True, "artifactRevision": revision}
    handle, staged = tempfile.mkstemp(prefix=f".{catalog.name}.", dir=catalog.parent)
    try:
        with os.fdopen(handle, "w") as file:
            file.write(json.dumps(document, indent=2) + "\n")
        saved = load_models(Path(staged))
        apply(context, policy)
        os.replace(staged, catalog)
    except BaseException:
        Path(staged).unlink(missing_ok=True)
        raise
    return saved


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Publish a model alias on the model API once its backend serves the requested model",
        epilog="Exit codes: 0 published, 1 Azure or kubectl call failed, 2 configuration error, "
        "3 backend not ready or serving another model or revision.",
    )
    parser.add_argument("--context", type=Path, required=True, help="ARM outputs of the main deployment")
    parser.add_argument("--alias", required=True, help="catalog alias to publish")
    parser.add_argument("--revision", help="AKS only: EXPORT_ID that the RayService serves")
    parser.add_argument("--models", type=Path, default=Path("config/models.json"))
    parser.add_argument("--auth", type=Path, default=Path("config/api-auth.json"))
    parser.add_argument("--rayservice", default="qwen-finetuned", help="RayService that serves AKS aliases")
    parser.add_argument("-n", "--namespace", default="model-serving")
    args = parser.parse_args()

    def observe(candidate: ModelEntry) -> BackendReadiness:
        try:
            if candidate["backend"] == "foundry":
                return observe_foundry(context, candidate["backendModel"], az=run_az)
            rayservice, pods = collect_serving(
                args.rayservice, args.namespace, lambda command: run_kubectl([*command, "--context", context.aksName])
            )
            readiness, notes = describe_serving(rayservice, pods)
        except (KeyError, json.JSONDecodeError) as error:
            raise RuntimeError(f"unexpected {candidate['backend']} status output: {error}") from error
        for note in notes:
            print(f"note: {note}", file=sys.stderr)
        return readiness

    try:
        context = load_context(args.context)
        auth = load_auth(args.auth, context)
        models = publish(
            args.models, args.alias, args.revision, context, auth, observe, lambda ctx, xml: apply_policy(ctx, xml, az=run_az)
        )
    except PublicationError as error:
        print(f"error: {error}; catalog and API policy are unchanged", file=sys.stderr)
        return 3
    except RuntimeError as error:
        print(f"error: {error}; catalog is unchanged", file=sys.stderr)
        return 1
    except (ConfigurationError, OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    published = [model["alias"] for model in models if model["published"]]
    print(f"published {args.alias} on {context.apimName}; published aliases: {', '.join(published)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
