"""Tool calling through the platform gateway, only for a model whose listing says tools are verified.

  python -m samples.client.tool_call --model foundry-chat

It first reads GET /v1/models. If the alias is not listed for this caller, or capabilities.tools is not true, it
exits 3 without calling the model. Only tools defined here run; any other tool name the model asks for stops the
sample. Inputs and exit codes: see samples/client/platform_client.py.
"""

import argparse
import json
import sys
from datetime import datetime, timezone

from samples.client.platform_client import run

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_utc_time",
            "description": "Returns the current UTC time in ISO 8601 format.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    }
]
LOCAL_TOOLS = {"get_utc_time": lambda arguments: datetime.now(timezone.utc).isoformat(timespec="seconds")}
MAX_ROUNDS = 3


def tools_verified(client, model: str) -> bool:
    for item in client.models.list():
        if item.id == model:
            capabilities = getattr(item, "capabilities", None)
            return isinstance(capabilities, dict) and capabilities.get("tools") is True
    return False


def main(argv=None, *, credential=None, out=None, err=None) -> int:
    parser = argparse.ArgumentParser(description="Call a model with tools through the platform gateway")
    parser.add_argument("--model", required=True, help="model alias whose capabilities.tools is true")
    parser.add_argument("--prompt", default="What time is it in UTC?")
    args = parser.parse_args(argv)
    out, err = out or sys.stdout, err or sys.stderr

    def call_with_tools(client) -> int:
        if not tools_verified(client, args.model):
            err.write(f"error: {args.model} is not listed with capabilities.tools=true for this caller\n")
            return 3
        messages = [{"role": "user", "content": args.prompt}]
        for _ in range(MAX_ROUNDS):
            response = client.chat.completions.create(model=args.model, messages=messages, tools=TOOLS)
            message = response.choices[0].message
            if not message.tool_calls:
                out.write((message.content or "") + "\n")
                return 0
            messages.append(message.model_dump(exclude_none=True))
            for call in message.tool_calls:
                tool = LOCAL_TOOLS.get(call.function.name)
                if tool is None:
                    err.write(f"error: the model asked for a tool this sample does not define: {call.function.name!r}\n")
                    return 1
                messages.append({"role": "tool", "tool_call_id": call.id, "content": tool(json.loads(call.function.arguments or "{}"))})
        err.write(f"error: no final answer after {MAX_ROUNDS} tool rounds\n")
        return 1

    return run(call_with_tools, credential=credential, err=err)


if __name__ == "__main__":
    sys.exit(main())
