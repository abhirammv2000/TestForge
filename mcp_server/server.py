"""
Atlassian MCP server (stdio transport).

Exposes Jira / Bitbucket / Confluence as MCP tools so any MCP-capable client
(our workflow, Claude Desktop, etc.) can drive the toolchain.

TESTFORGE_BACKEND picks where the data lives:
    mock       (default) local files via mock_store, no accounts needed
    atlassian  a real Atlassian Cloud site via atlassian_store, configured in .env

Run directly for a quick smoke test:
    python -m mcp_server.server        # speaks MCP over stdio, waits for a client
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

from mcp_server import atlassian_store, mock_store

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

BACKENDS = {"mock": mock_store, "atlassian": atlassian_store}
BACKEND = os.getenv("TESTFORGE_BACKEND", "mock")
if BACKEND not in BACKENDS:
    raise SystemExit(f"TESTFORGE_BACKEND must be one of {sorted(BACKENDS)}, got {BACKEND!r}")
store = BACKENDS[BACKEND]

mcp = FastMCP(f"atlassian-{BACKEND}")


# --------------------------------------------------------------------------- Jira
@mcp.tool()
def get_jira_issue(key: str) -> str:
    """Fetch a full Jira issue (description, acceptance criteria, flowchart) by key.

    Args:
        key: Issue key such as "MXL-101" (mock) or "KAN-1" (Jira).
    Returns:
        JSON string of the issue.
    """
    return json.dumps(store.get_jira_issue(key), indent=2)


@mcp.tool()
def search_jira(status: str = "") -> str:
    """List Jira issues, optionally filtered by status (e.g. "Ready for Test")."""
    return json.dumps(store.search_jira(status or None), indent=2)


# ---------------------------------------------------------------------- Bitbucket
@mcp.tool()
def get_bitbucket_file(repo_path: str) -> str:
    """Fetch the source of a file under test from Bitbucket by repo-relative path.

    Args:
        repo_path: e.g. "sut/provisioning.py".
    """
    return store.get_bitbucket_file(repo_path)


# --------------------------------------------------------------------- Confluence
@mcp.tool()
def get_confluence_page(page_id: str) -> str:
    """Read a Confluence page by id."""
    return json.dumps(store.get_confluence_page(page_id), indent=2)


@mcp.tool()
def publish_confluence_page(title: str, body: str, parent_id: str = "TEST-HOME") -> str:
    """Create or update a Confluence page under ``parent_id`` and return its record."""
    record = store.publish_confluence_page(title, body, parent_id)
    return json.dumps(record, indent=2)


if __name__ == "__main__":
    mcp.run()
