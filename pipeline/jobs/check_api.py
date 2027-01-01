"""Live gate: verify LegmtClient can reach the real Montana Legislature API.

One polite request to a public state API.

Run with:  uv run python -m pipeline.jobs.check_api
"""

from __future__ import annotations

import json

from pipeline.fetch.client import LegmtClient, run


async def _check() -> dict:
    async with LegmtClient() as client:
        return await client.get_json("/bills/v1/activeSessions/getActiveSession")


def main() -> None:
    result = run(_check())
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
