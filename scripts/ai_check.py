"""Check an AI engine with HomeMind's own client.

Usage (from the repo root):
    .venv/Scripts/python scripts/ai_check.py http://192.168.1.100:8000/v1
    .venv/Scripts/python scripts/ai_check.py https://api.x.ai/v1 \\
        --model grok-4 --key-env XAI_API_KEY

Pass API keys through an environment variable (--key-env), never on the
command line. Lists models, sends the setup test message, then a sample
pattern-review prompt like the one Phase 4 will use.
"""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import sys
import time

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components" / "homemind"))

from ai_client import AIClient, AIError  # noqa: E402

SAMPLE = (
    "You review patterns found in a smart home's history and decide whether "
    "each is worth automating. Answer in one short sentence.\n\n"
    "Pattern: after midnight, 'Bedroom motion' turns on, and within 20 seconds "
    "'Bathroom light' turns on. Seen 41 of the last 45 nights (91%). The light "
    "is turned off by hand about 4 minutes later. Should HomeMind suggest an "
    "automation, and what should it do?"
)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url")
    parser.add_argument("--model")
    parser.add_argument("--key-env", help="name of an env var holding the API key")
    args = parser.parse_args()
    key = os.environ.get(args.key_env, "") if args.key_env else None

    async with aiohttp.ClientSession() as session:
        client = AIClient(session, args.url, key)
        try:
            models = await client.async_list_models()
            print("models:", models or "(no /models endpoint)")
            client.model = args.model or (models[0] if models else None)
            print("using:", client.model)

            start = time.monotonic()
            result = await client.async_test()
            print(f"test reply: {result.text!r} ({time.monotonic() - start:.1f}s)")

            start = time.monotonic()
            result = await client.async_chat(
                [{"role": "user", "content": SAMPLE}], max_tokens=1500
            )
            print(
                f"sample review ({time.monotonic() - start:.1f}s, "
                f"{result.completion_tokens} tokens):\n  {result.text}"
            )
        except AIError as err:
            sys.exit(f"FAILED ({err.reason}): {err}")


if __name__ == "__main__":
    asyncio.run(main())
