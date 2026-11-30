"""Ask Tectum one question through the gateway and print the answer.

    python3 -m venv ~/tectum-client
    ~/tectum-client/bin/pip install "mcp>=1.12,<2"
    ~/tectum-client/bin/python examples/ask.py "Why is the sky blue?"

Run it from the repository directory on the host where the stack runs: it reads the
gateway key from ./.env (or TECTUM_GATEWAY_KEY) and never prints it. Set TECTUM_GATEWAY_URL
to reach a gateway somewhere else.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

URL = os.environ.get("TECTUM_GATEWAY_URL", "http://127.0.0.1:4710/mcp")
POLL_S = 15
GIVE_UP_AFTER_S = 900


def gateway_key() -> str:
    if os.environ.get("TECTUM_GATEWAY_KEY"):
        return os.environ["TECTUM_GATEWAY_KEY"]
    env = pathlib.Path(".env")
    if env.is_file():
        for line in env.read_text().splitlines():
            if line.startswith("TECTUM_GATEWAY_KEY="):
                return line.split("=", 1)[1].strip()
    raise SystemExit("No gateway key: run this from the repository directory after ./tectum init, "
                     "or set TECTUM_GATEWAY_KEY.")


def reply(result) -> dict:
    """A tool result as a dict. A refused, limited or timed-out call is a plain sentence."""
    text = result.content[0].text if result.content else ""
    try:
        return json.loads(text)
    except ValueError:
        raise SystemExit(f"The gateway answered: {text}") from None


async def main(question: str) -> None:
    headers = {"Authorization": f"Bearer {gateway_key()}"}
    async with streamablehttp_client(URL, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            # Ask once. The reply comes at once: done (from memory) or queued, with a run id.
            run = reply(await session.call_tool("reason__reason_ask", {"question": question}))
            print(f"run {run['run_id']}: {run['state']}", flush=True)
            waited = 0
            # Then poll. Never ask again: that would start a second run.
            while run["state"] not in ("done", "failed") and waited < GIVE_UP_AFTER_S:
                await asyncio.sleep(POLL_S)
                waited += POLL_S
                run = {**run, **reply(await session.call_tool(
                    "reason__reason_status", {"run_id": run["run_id"]}))}
                print(f"  {run['state']}", flush=True)
            if run["state"] != "done":
                for note in run.get("notes") or []:
                    print("  note:", note)
                raise SystemExit(f"run {run['run_id']} is {run['state']}: {run.get('error') or 'still waiting'}")
            print(f"agreement {run.get('agreement')}, claims {run.get('claim_counts')}\n")
            print(run.get("synthesis"))


if __name__ == "__main__":
    asyncio.run(main(" ".join(sys.argv[1:]) or "Why is the sky blue?"))
