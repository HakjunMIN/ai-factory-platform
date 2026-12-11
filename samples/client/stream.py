"""Streams a reply through the platform gateway, printing each chunk as it arrives (SSE).

  python -m samples.client.stream --model qwen-finetuned --prompt "..."

The gateway forwards chunks without buffering. If the backend fails mid-stream, the chunks received so far stay
printed and the sample exits 1; the gateway does not retry or switch models. Inputs and exit codes: see
samples/client/platform_client.py.
"""

import argparse
import sys

from samples.client.platform_client import run


def main(argv=None, *, credential=None, out=None, err=None) -> int:
    parser = argparse.ArgumentParser(description="Stream a model reply through the platform gateway")
    parser.add_argument("--model", required=True, help="model alias whose capabilities.streaming is true")
    parser.add_argument("--prompt", required=True)
    args = parser.parse_args(argv)
    out = out or sys.stdout

    def stream(client) -> int:
        chunks = client.chat.completions.create(
            model=args.model,
            messages=[{"role": "user", "content": args.prompt}],
            stream=True,
        )
        try:
            for chunk in chunks:
                for choice in chunk.choices:
                    if choice.delta and choice.delta.content:
                        out.write(choice.delta.content)
                        out.flush()
        finally:
            out.write("\n")
            out.flush()
        return 0

    return run(stream, credential=credential, err=err)


if __name__ == "__main__":
    sys.exit(main())
