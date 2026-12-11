"""Renders and applies the APIM policy of the unified model API from the model catalog.

The policy is the only place an alias becomes a backend. It is rendered from config/models.json so the catalog,
the model list and the routing never disagree, and it is applied after every Bicep deployment because Bicep
creates the API without a policy.
"""

import json
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from string import Template
from urllib.parse import urlparse
from xml.sax.saxutils import escape

from scripts.lib.context import AuthSettings, ConfigurationError, DeploymentContext, require_backend

ROOT = Path(__file__).resolve().parents[2]
POLICY_TEMPLATE = ROOT / "platform/apim/policy.xml.tmpl"
MODEL_API_ID = "model-api"
POLICY_API_VERSION = "2024-05-01"
CALLS_PER_MINUTE_NAMED_VALUE = "{{model-api-calls-per-minute}}"
DEFAULT_BACKEND_IDS = {"foundry": "foundry", "aks": "aks"}

GUID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")
APP_ID_URI = re.compile(r"api://[A-Za-z0-9][A-Za-z0-9._~/-]{0,199}")
ORIGIN = re.compile(r"https://[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*(:[0-9]{1,5})?")
ALIAS = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
ROLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}")
BACKEND_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
BACKEND_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,79}")

Runner = Callable[[list[str]], subprocess.CompletedProcess]

ERRORS = {
    "unidentified": (401, "Unauthorized", "invalid_token", "The access token does not identify a tenant and an object."),
    "missing_scope": (403, "Forbidden", "insufficient_scope", "Delegated tokens need the Models.Invoke scope."),
    "missing_model": (400, "Bad Request", "invalid_request", "The request body must be JSON with a model alias."),
    "unknown_model": (404, "Not Found", "model_not_found", "The model alias is not published."),
    "forbidden_model": (403, "Forbidden", "model_forbidden", "The caller is not allowed to use this model."),
    "streaming_unsupported": (400, "Bad Request", "unsupported_capability", "This model does not support streaming."),
    "tools_unsupported": (400, "Bad Request", "unsupported_capability", "This model does not support tool calling."),
    "unknown_backend": (500, "Internal Server Error", "routing_error", "The model route has no backend."),
    "backend_timeout": (504, "Gateway Timeout", "backend_timeout", "The model backend did not respond in time."),
    "backend_unavailable": (502, "Bad Gateway", "backend_unavailable", "The model backend is unreachable."),
}


def _attribute(value: str) -> str:
    return escape(value, {'"': "&quot;", "'": "&apos;"})


def _error(status: int, reason: str, code: str, message: str) -> str:
    body = (
        '@(new JObject(new JProperty("error", new JObject('
        f'new JProperty("code", "{code}"), new JProperty("message", "{message}"), '
        'new JProperty("correlation_id", context.RequestId.ToString())))).ToString())'
    )
    return "\n".join(
        [
            "        <return-response>",
            f'          <set-status code="{status}" reason="{reason}" />',
            '          <set-header name="Content-Type" exists-action="override">',
            "            <value>application/json</value>",
            "          </set-header>",
            '          <set-header name="x-correlation-id" exists-action="override">',
            "            <value>@(context.RequestId.ToString())</value>",
            "          </set-header>",
            f"          <set-body>{escape(body)}</set-body>",
            "        </return-response>",
        ]
    )


def validate_auth(auth: Mapping) -> AuthSettings:
    tenant = auth.get("tenantId")
    if not isinstance(tenant, str) or not GUID.fullmatch(tenant):
        raise ConfigurationError("tenantId must be the Entra tenant GUID")
    audience = auth.get("audience")
    if not isinstance(audience, str) or not (GUID.fullmatch(audience) or APP_ID_URI.fullmatch(audience)):
        raise ConfigurationError("audience must be the API application client ID or its api:// Application ID URI")
    origins = auth.get("allowedOrigins")
    if not isinstance(origins, list) or not origins:
        raise ConfigurationError("allowedOrigins must list the developer portal origin")
    for origin in origins:
        if not isinstance(origin, str) or not ORIGIN.fullmatch(origin):
            raise ConfigurationError("allowedOrigins must be https origins without a path or wildcard")
    return AuthSettings(tenantId=tenant, audience=audience, allowedOrigins=list(origins))


def load_auth(path: Path, context: DeploymentContext) -> AuthSettings:
    """Reads the Entra settings; CORS allows only the developer portal of this deployment."""
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or set(data) != {"tenantId", "audience"}:
        raise ConfigurationError(f"{path} must contain exactly tenantId and audience")
    portal = urlparse(context.apimPortalUrl)
    if portal.path not in ("", "/") or portal.query or portal.fragment:
        raise ConfigurationError("apimPortalUrl must be an origin")
    return validate_auth({**data, "allowedOrigins": [f"{portal.scheme}://{portal.netloc}".lower()]})


def _boolean(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigurationError(f"{name} must be a boolean")
    return value


def _validated_models(models: Sequence[Mapping]) -> list[Mapping]:
    aliases: set[str] = set()
    for model in models:
        alias = model.get("alias")
        if not isinstance(alias, str) or not ALIAS.fullmatch(alias) or alias in aliases:
            raise ConfigurationError("Model aliases must be unique, valid identifiers")
        aliases.add(alias)
        if model.get("backend") not in DEFAULT_BACKEND_IDS:
            raise ConfigurationError(f"{alias}: backend must be foundry or aks")
        role = model.get("requiredRole")
        if not isinstance(role, str) or not ROLE.fullmatch(role):
            raise ConfigurationError(f"{alias}: requiredRole must be an app role value without spaces or quotes")
        backend_model = model.get("backendModel")
        if not isinstance(backend_model, str) or not BACKEND_MODEL.fullmatch(backend_model):
            raise ConfigurationError(f"{alias}: backendModel contains characters the policy cannot carry")
        capabilities = model.get("capabilities")
        if not isinstance(capabilities, Mapping):
            raise ConfigurationError(f"{alias}: capabilities must be an object")
        for name in ("chat", "streaming", "tools"):
            _boolean(capabilities.get(name), f"{alias}: capabilities.{name}")
        if not capabilities["chat"]:
            raise ConfigurationError(f"{alias}: only chat models are supported")
        _boolean(model.get("published"), f"{alias}: published")
    return [model for model in models if model["published"]]


def _csharp(value: bool) -> str:
    return "true" if value else "false"


def _route(model: Mapping) -> str:
    capabilities = model["capabilities"]
    variables = [
        ("model-role", _attribute(model["requiredRole"])),
        ("model-backend", model["backend"]),
        ("backend-model", _attribute(model["backendModel"])),
        ("model-streaming", f"@({_csharp(capabilities['streaming'])})"),
        ("model-tools", f"@({_csharp(capabilities['tools'])})"),
    ]
    alias = _attribute(model["alias"])
    lines = [f"""      <when condition='@((string)context.Variables["requested-model"] == "{alias}")'>"""]
    lines += [f'        <set-variable name="{name}" value="{value}" />' for name, value in variables]
    lines.append("      </when>")
    return "\n".join(lines)


def _listing(model: Mapping) -> str:
    capabilities = model["capabilities"]
    flags = ", ".join(f'new JProperty("{name}", {_csharp(capabilities[name])})' for name in ("chat", "streaming", "tools"))
    line = (
        f'if (roles.Contains(" {model["requiredRole"]} ")) {{ data.Add(new JObject(new JProperty("id", "{model["alias"]}"), '
        f'new JProperty("object", "model"), new JProperty("owned_by", "ai-factory"), '
        f"new JProperty(\"capabilities\", new JObject({flags})))); }}"
    )
    return "            " + escape(line)


def render_policy(
    models: Sequence[Mapping],
    auth: Mapping,
    *,
    backend_ids: Mapping[str, str] | None = None,
    calls_per_minute: int | None = None,
) -> str:
    """Returns the API policy XML; only published aliases appear in it."""
    settings = validate_auth(auth)
    published = _validated_models(models)
    backends = {**DEFAULT_BACKEND_IDS, **(backend_ids or {})}
    if set(backends) != set(DEFAULT_BACKEND_IDS) or not all(
        isinstance(item, str) and BACKEND_ID.fullmatch(item) for item in backends.values()
    ):
        raise ConfigurationError("backend_ids must map foundry and aks to APIM backend ids")
    if calls_per_minute is None:
        calls = CALLS_PER_MINUTE_NAMED_VALUE
    elif type(calls_per_minute) is int and calls_per_minute >= 1:
        calls = str(calls_per_minute)
    else:
        raise ConfigurationError("calls_per_minute must be a positive integer")
    values = {
        "origins": "\n".join(f"        <origin>{escape(origin)}</origin>" for origin in settings["allowedOrigins"]),
        "tenant_id": _attribute(settings["tenantId"]),
        "audience": escape(settings["audience"]),
        "calls": calls,
        "model_list": "\n".join(_listing(model) for model in published),
        "routes": "\n".join(_route(model) for model in published),
        "foundry_backend": backends["foundry"],
        "aks_backend": backends["aks"],
        **{name: _error(*details) for name, details in ERRORS.items()},
    }
    return Template(POLICY_TEMPLATE.read_text()).substitute(values)


def check_published(models: Sequence[Mapping], context: DeploymentContext) -> None:
    """Refuses to route a published alias to a backend this deployment does not have."""
    for model in models:
        if not model["published"]:
            continue
        require_backend(context, model["backend"])
        if model["backend"] == "foundry" and model["backendModel"] != context.foundryDeploymentName:
            raise ConfigurationError(
                f"{model['alias']}: backendModel must equal the foundryDeploymentName output "
                f"({context.foundryDeploymentName})"
            )


def policy_url(context: DeploymentContext, api_id: str = MODEL_API_ID) -> str:
    return (
        "https://management.azure.com/subscriptions/{subscriptionId}"
        f"/resourceGroups/{context.resourceGroup}/providers/Microsoft.ApiManagement/service/{context.apimName}"
        f"/apis/{api_id}/policies/policy?api-version={POLICY_API_VERSION}"
    )


def run_az(args: list[str]) -> subprocess.CompletedProcess:
    result = subprocess.run(["az", *args], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"az {args[0]} failed")
    return result


def apply_policy(context: DeploymentContext, xml: str, *, api_id: str = MODEL_API_ID, az: Runner = run_az) -> None:
    """Replaces the whole API policy; az rest resolves {subscriptionId} from the signed-in account."""
    with tempfile.TemporaryDirectory() as directory:
        body = Path(directory) / "policy.json"
        body.write_text(json.dumps({"properties": {"format": "xml", "value": xml}}))
        az(["rest", "--method", "put", "--url", policy_url(context, api_id), "--body", f"@{body}"])
