"""Streamable HTTP MCP server entrypoint for `netplan-occ`."""

from __future__ import annotations

import os

from .live import NetPlanEnv


def main() -> None:
    NetPlanEnv().create_app().run(
        transport="http",
        host=os.environ.get("MCP_HOST", "0.0.0.0"),
        port=int(os.environ.get("MCP_PORT", "18765")),
        show_banner=False,
    )


if __name__ == "__main__":
    main()
