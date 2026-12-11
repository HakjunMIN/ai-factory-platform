"""Shared setup for the client samples: gateway inputs from the environment, the OpenAI client, error reporting.

Inputs (never printed):
  AI_PLATFORM_BASE_URL          <apimGatewayUrl>/ai/v1, the same for every model alias
  AI_PLATFORM_SCOPE             token scope of the Entra API app, for example api://<API app client ID>/.default
  AI_PLATFORM_SUBSCRIPTION_KEY  APIM subscription key of the ai-models product

The access token comes from azure-identity (DefaultAzureCredential: az login locally, managed or workload identity
when deployed) and is refreshed per request. Exit codes: 0 success, 1 gateway or token failure, 2 configuration error,
3 the model is not usable for this sample.
"""

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TextIO
from urllib.parse import urlsplit

import openai
from azure.core.credentials import TokenCredential
from azure.core.exceptions import ClientAuthenticationError
from azure.identity import DefaultAzureCredential, get_bearer_token_provider

BASE_URL = "AI_PLATFORM_BASE_URL"
SCOPE = "AI_PLATFORM_SCOPE"
SUBSCRIPTION_KEY = "AI_PLATFORM_SUBSCRIPTION_KEY"
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


class SettingsError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    base_url: str
    scope: str
    subscription_key: str = field(repr=False)


def read_settings(environ=os.environ) -> Settings:
    values = {name: environ.get(name, "").strip() for name in (BASE_URL, SCOPE, SUBSCRIPTION_KEY)}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise SettingsError(f"set {', '.join(missing)}")
    url = urlsplit(values[BASE_URL])
    if url.scheme != "https" and not (url.scheme == "http" and url.hostname in LOOPBACK_HOSTS):
        raise SettingsError(f"{BASE_URL} must be an https URL; the token and subscription key are sent to it")
    return Settings(values[BASE_URL].rstrip("/"), values[SCOPE], values[SUBSCRIPTION_KEY])


def create_client(settings: Settings, credential: TokenCredential | None = None) -> openai.OpenAI:
    token = get_bearer_token_provider(credential or DefaultAzureCredential(), settings.scope)
    return openai.OpenAI(
        base_url=settings.base_url,
        api_key=token,
        default_headers={"Ocp-Apim-Subscription-Key": settings.subscription_key},
    )


def describe_error(error: openai.APIError) -> str:
    code = error.code or (error.body.get("code") if isinstance(error.body, dict) else None) or "unknown"
    if isinstance(error, openai.APIStatusError):
        correlation = error.response.headers.get("x-correlation-id", "none")
        return f"error: HTTP {error.status_code} code={code} correlation_id={correlation}"
    if isinstance(error, openai.APIConnectionError):
        return "error: could not reach the gateway at AI_PLATFORM_BASE_URL"
    return f"error: the response stream failed: code={code}"


def run(
    action: Callable[[openai.OpenAI], int],
    *,
    credential: TokenCredential | None = None,
    err: TextIO | None = None,
) -> int:
    err = err or sys.stderr
    try:
        client = create_client(read_settings(), credential)
        return action(client)
    except SettingsError as error:
        err.write(f"error: {error}\n")
        return 2
    except ClientAuthenticationError as error:
        err.write(f"error: could not get an access token for AI_PLATFORM_SCOPE ({type(error).__name__})\n")
        return 1
    except openai.APIError as error:
        err.write(describe_error(error) + "\n")
        return 1
