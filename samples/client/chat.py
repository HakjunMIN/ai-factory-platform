"""Calls one model alias through the platform gateway and prints the reply.

  python -m samples.client.chat --model foundry-chat --prompt "Summarize KubeRay in one sentence."
  python -m samples.client.chat --model qwen-finetuned --prompt "..."

Inputs and exit codes: see samples/client/platform_client.py.
"""

import argparse
import sys

from samples.client.platform_client import run


def main(argv=None, *, credential=None, out=None, err=None) -> int:
    parser = argparse.ArgumentParser(description="Call a model alias through the platform gateway")
    parser.add_argument("--model", required=True, help="model alias from GET /v1/models")
    parser.add_argument("--prompt", required=True)
    args = parser.parse_args(argv)
    out = out or sys.stdout

    def chat(client) -> int:
        response = client.chat.completions.create(
            model=args.model,
            messages=[{"role": "user", "content": args.prompt}],
        )
        out.write((response.choices[0].message.content or "") + "\n")
        return 0

    return run(chat, credential=credential, err=err)


if __name__ == "__main__":
    sys.exit(main())
