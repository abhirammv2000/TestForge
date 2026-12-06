"""Tests for mcp_server/atlassian_store.py.

No request leaves the machine: atlassian_store._transport is replaced with an
httpx.MockTransport that plays the Jira, Bitbucket and Confluence APIs.
"""

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import pytest

from mcp_server import atlassian_store as store
from workflow import analyze, llm

FIXTURES = sorted((Path(__file__).resolve().parent.parent / "data" / "jira").glob("*.json"))


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    for name, value in {
        "ATLASSIAN_SITE": "https://example.atlassian.net",
        "ATLASSIAN_EMAIL": "me@example.com",
        "ATLASSIAN_API_TOKEN": "jira-token",
        "JIRA_PROJECT_KEY": "KAN",
        "CONFLUENCE_SPACE_KEY": "TestForge",
        "BITBUCKET_WORKSPACE": "ws",
        "BITBUCKET_REPO": "repo",
        "BITBUCKET_API_TOKEN": "bb-token",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("BITBUCKET_BRANCH", raising=False)


def _serve(monkeypatch, handler):
    """Route every request to ``handler`` and record it."""
    seen = []

    def wrapped(request):
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(store, "_transport", httpx.MockTransport(wrapped))
    return seen


def _jira_issue(ticket, key="KAN-1", labels=("ready-for-test",)):
    return {"key": key, "fields": {
        "summary": ticket["summary"],
        "labels": list(labels),
        "status": {"name": "To Do"},
        "issuetype": {"name": "Story"},
        "description": store.ticket_to_adf(ticket),
    }}


# ------------------------------------------------------------------ descriptions
@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_ticket_survives_the_round_trip_through_a_jira_description(path):
    ticket = json.loads(path.read_text(encoding="utf-8"))
    fields = store.adf_to_ticket_fields(store.ticket_to_adf(ticket))
    for name in ("description", "acceptance_criteria", "flowchart_mermaid",
                 "component", "target_module", "target_function", "examples"):
        assert fields[name] == ticket[name], name


def test_description_has_no_empty_text_nodes():
    # Jira rejects a text node with an empty string.
    ticket = json.loads(FIXTURES[0].read_text(encoding="utf-8"))
    ticket["description"] = "First.\n\n\n\nSecond."
    doc = store.ticket_to_adf(ticket)

    def texts(node):
        if node.get("type") == "text":
            yield node["text"]
        for child in node.get("content", []):
            yield from texts(child)

    assert all(t for t in texts(doc))


def test_parser_ignores_extra_attributes_jira_adds():
    ticket = json.loads(FIXTURES[0].read_text(encoding="utf-8"))
    doc = store.ticket_to_adf(ticket)
    for node in doc["content"]:
        node.setdefault("attrs", {})["localId"] = "abc123"
    assert store.adf_to_ticket_fields(doc)["examples"] == ticket["examples"]


# -------------------------------------------------------------------------- Jira
def test_get_jira_issue_returns_the_mock_ticket_shape(monkeypatch):
    ticket = json.loads(FIXTURES[0].read_text(encoding="utf-8"))
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json=_jira_issue(ticket)))
    issue = store.get_jira_issue("KAN-1")
    assert seen[0].url.path == "/rest/api/3/issue/KAN-1"
    assert seen[0].headers["authorization"].startswith("Basic ")
    assert issue["key"] == "KAN-1"
    assert issue["status"] == "Ready for Test"
    assert issue["target_function"] == ticket["target_function"]
    assert issue["examples"] == ticket["examples"]
    assert issue["url"] == "https://example.atlassian.net/browse/KAN-1"


def test_status_without_the_label_is_the_jira_status(monkeypatch):
    ticket = json.loads(FIXTURES[0].read_text(encoding="utf-8"))
    _serve(monkeypatch, lambda r: httpx.Response(200, json=_jira_issue(ticket, labels=())))
    assert store.get_jira_issue("KAN-1")["status"] == "To Do"


def test_unknown_issue_raises_keyerror(monkeypatch):
    _serve(monkeypatch, lambda r: httpx.Response(404, json={}))
    with pytest.raises(KeyError):
        store.get_jira_issue("KAN-99")


def test_search_ready_for_test_uses_the_label_and_follows_pages(monkeypatch):
    tickets = [json.loads(p.read_text(encoding="utf-8")) for p in FIXTURES]

    def handler(request):
        if "nextPageToken" not in request.url.params:
            return httpx.Response(200, json={"issues": [_jira_issue(tickets[0], "KAN-1")],
                                             "nextPageToken": "p2", "isLast": False})
        return httpx.Response(200, json={"issues": [_jira_issue(tickets[1], "KAN-2")],
                                         "isLast": True})

    seen = _serve(monkeypatch, handler)
    results = store.search_jira("Ready for Test")
    assert seen[0].url.path == "/rest/api/3/search/jql"
    assert 'labels = "ready-for-test"' in seen[0].url.params["jql"]
    assert [r["key"] for r in results] == ["KAN-1", "KAN-2"]
    assert results[1]["target_function"] == tickets[1]["target_function"]


def test_any_other_status_filters_on_jira_status(monkeypatch):
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={"issues": [], "isLast": True}))
    assert store.search_jira("Done") == []
    assert 'status = "Done"' in seen[0].url.params["jql"]


def test_jira_error_is_raised_with_the_status_code(monkeypatch):
    _serve(monkeypatch, lambda r: httpx.Response(401, text="Unauthorized"))
    with pytest.raises(RuntimeError, match="401"):
        store.search_jira()


# --------------------------------------------------------------------- Bitbucket
def test_get_bitbucket_file_reads_the_branch(monkeypatch):
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, text="def f():\n    pass\n"))
    assert store.get_bitbucket_file("sut/provisioning.py").startswith("def f")
    assert seen[0].url.path == "/2.0/repositories/ws/repo/src/main/sut/provisioning.py"


def test_missing_bitbucket_file_raises_filenotfound(monkeypatch):
    _serve(monkeypatch, lambda r: httpx.Response(404, json={}))
    with pytest.raises(FileNotFoundError):
        store.get_bitbucket_file("sut/missing.py")


@pytest.mark.parametrize("bad", ["../secrets.txt", "sut/../../x", "/etc/passwd", ""])
def test_bitbucket_paths_cannot_escape_the_repo(monkeypatch, bad):
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, text=""))
    with pytest.raises(ValueError):
        store.get_bitbucket_file(bad)
    assert seen == []


def test_put_bitbucket_file_commits_to_the_branch(monkeypatch):
    seen = _serve(monkeypatch, lambda r: httpx.Response(201))
    store.put_bitbucket_file("sut/provisioning.py", "x = 1\n", "Add the module")
    body = seen[0].content.decode()
    assert seen[0].method == "POST"
    assert seen[0].url.path == "/2.0/repositories/ws/repo/src"
    assert 'name="sut/provisioning.py"' in body and "x = 1" in body
    assert 'name="branch"' in body and "main" in body


# -------------------------------------------------------------------- Confluence
def _report_markdown(monkeypatch, narrative):
    monkeypatch.setattr(llm, "pick_model", lambda: "qwen2.5-coder:7b")
    issue = {"key": "KAN-1", "summary": "IPv4 <validation> & more",
             "target_function": "validate_ipv4", "target_module": "sut/provisioning.py"}
    results = [{"framework": "pytest", "passed": 1, "failed": 1, "total": 2, "repairs": 0,
                "cases": [{"name": "test_ok[1.2.3.4-True]", "status": "PASS", "message": ""},
                          {"name": "test_bad", "status": "FAIL", "message": "assert 1 < 0"}]}]
    return analyze.build_report(issue, results, narrative)[1]


def test_report_converts_to_well_formed_storage(monkeypatch):
    body = _report_markdown(monkeypatch, "All good except <b>one</b> & a `case`.")
    storage = store.markdown_to_storage(body)
    root = ET.fromstring(f"<root>{storage}</root>")  # raises if not well-formed
    assert root.find("h1").text.startswith("Test Execution Summary")
    assert [th.text for th in root.iter("th")][:3] == ["Framework", "Passed", "Failed"]
    assert [td.text for td in root.iter("td")][:4] == ["pytest", "1", "1", "2"]
    assert "&lt;b&gt;one&lt;/b&gt; &amp; a <code>case</code>" in storage
    assert "assert 1 &lt; 0" in storage
    assert "---" not in storage  # the table separator row is dropped


def test_inline_markup():
    assert store.markdown_to_storage("**bold** `code` _(note)_ snake_case_name") == (
        "<p><strong>bold</strong> <code>code</code> <em>(note)</em> snake_case_name</p>"
    )


class FakeConfluence:
    """Just enough of the Confluence v2 API for publish_confluence_page."""

    def __init__(self):
        self.pages = {}
        self.next_id = 100

    def __call__(self, request):
        path, params = request.url.path, request.url.params
        if path == "/wiki/api/v2/spaces":
            return httpx.Response(200, json={"results": [
                {"id": "77", "key": params["keys"], "homepageId": "1"}]})
        if path == "/wiki/api/v2/pages" and request.method == "GET":
            hits = [p for p in self.pages.values() if p["title"] == params["title"]]
            return httpx.Response(200, json={"results": hits})
        if path == "/wiki/api/v2/pages" and request.method == "POST":
            data = json.loads(request.content)
            page = {"id": str(self.next_id), "title": data["title"], "parentId": data.get("parentId"),
                    "version": {"number": 1}, "body": data["body"]["value"],
                    "_links": {"webui": f"/spaces/TestForge/pages/{self.next_id}"}}
            self.next_id += 1
            self.pages[page["id"]] = page
            return httpx.Response(200, json=page)
        page_id = path.rsplit("/", 1)[-1]
        if request.method == "GET":
            return httpx.Response(200, json=self.pages[page_id])
        if request.method == "PUT":
            data = json.loads(request.content)
            page = self.pages[page_id]
            assert data["version"]["number"] == page["version"]["number"] + 1
            page.update(version={"number": data["version"]["number"]}, body=data["body"]["value"])
            return httpx.Response(200, json=page)
        return httpx.Response(500)


def test_publish_creates_the_parent_then_updates_in_place(monkeypatch):
    fake = FakeConfluence()
    _serve(monkeypatch, fake)

    first = store.publish_confluence_page("Test Report: KAN-1", "# Run 1")
    parent = next(p for p in fake.pages.values() if p["title"] == store.REPORTS_PARENT_TITLE)
    report = fake.pages[first["id"]]
    assert parent["parentId"] == "1"  # under the space homepage
    assert report["parentId"] == parent["id"]
    assert first["version"] == 1
    assert first["url"] == f"https://example.atlassian.net/wiki/spaces/TestForge/pages/{first['id']}"

    second = store.publish_confluence_page("Test Report: KAN-1", "# Run 2")
    assert second["id"] == first["id"]
    assert second["version"] == 2
    assert fake.pages[first["id"]]["body"] == "<h1>Run 2</h1>"
    assert len(fake.pages) == 2  # parent + one report, no duplicate


def test_missing_settings_name_the_variable(monkeypatch):
    monkeypatch.delenv("ATLASSIAN_API_TOKEN")
    with pytest.raises(RuntimeError, match="ATLASSIAN_API_TOKEN"):
        store.get_jira_issue("KAN-1")
