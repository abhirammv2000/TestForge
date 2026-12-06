"""Starts the real MCP server over stdio and calls it the way the workflow does.

The other tests import the stores directly, so they cannot see a server that
fails to start (an mcp 2.x install did exactly that). This one can.
"""

import asyncio
import json

from workflow.mcp_client import atlassian_session


def test_mock_server_starts_and_serves_the_tools():
    async def run():
        async with atlassian_session("mock") as tools:
            names = await tools.list_tools()
            issues = json.loads(await tools.search_jira("Ready for Test"))
            issue = json.loads(await tools.get_jira_issue("MXL-101"))
            source = await tools.get_bitbucket_file(issue["target_module"])
            return names, issues, issue, source

    names, issues, issue, source = asyncio.run(run())
    assert {"get_jira_issue", "search_jira", "get_bitbucket_file",
            "get_confluence_page", "publish_confluence_page"} <= set(names)
    assert [i["key"] for i in issues] == ["MXL-101", "MXL-102", "MXL-103"]
    assert issue["target_function"] == "validate_ipv4"
    assert "def validate_ipv4" in source
