"""
Backing store for the MCP server that talks to a real Atlassian Cloud site.

Same functions as mock_store, so the MCP tools and the workflow do not change:
  * Jira issues       -> Jira Cloud REST API v3
  * Bitbucket source  -> Bitbucket Cloud REST API 2.0
  * Confluence pages  -> Confluence Cloud REST API v2

A ticket is stored in Jira the way a person would write it: the description,
an "Acceptance criteria" list, a Mermaid flowchart, and a "TestForge spec"
JSON block that names the function under test and lists the known
input/output examples. get_jira_issue reads those parts back into the same
dict shape the mock tickets in data/jira/ use.

Jira's default workflow has no "Ready for Test" status, so that status is a
label (ready-for-test) on the ticket.

Settings come from the environment (see .env.example): ATLASSIAN_SITE,
ATLASSIAN_EMAIL, ATLASSIAN_API_TOKEN, JIRA_PROJECT_KEY, CONFLUENCE_SPACE_KEY,
BITBUCKET_WORKSPACE, BITBUCKET_REPO, BITBUCKET_API_TOKEN and optionally
BITBUCKET_BRANCH.
"""

from __future__ import annotations

import html
import json
import os
import re

import httpx

READY_STATUS = "Ready for Test"
READY_LABEL = "ready-for-test"
REPORTS_PARENT_TITLE = "Automated Test Reports"
SPEC_HEADING = "TestForge spec"
CRITERIA_HEADING = "Acceptance criteria"
FLOWCHART_HEADING = "Flowchart"
SPEC_FIELDS = ("component", "target_module", "target_function", "examples")
TIMEOUT = 30.0

# Tests replace this with an httpx.MockTransport so no request leaves the machine.
_transport: httpx.BaseTransport | None = None


def _env(name: str, default: str | None = None) -> str:
    value = os.getenv(name, default)
    if not value:
        raise RuntimeError(f"{name} is not set; see .env.example")
    return value


def _site() -> str:
    return _env("ATLASSIAN_SITE").rstrip("/")


def _client(base_url: str, token_var: str) -> httpx.Client:
    return httpx.Client(
        base_url=base_url,
        auth=(_env("ATLASSIAN_EMAIL"), _env(token_var)),
        headers={"Accept": "application/json"},
        timeout=TIMEOUT,
        transport=_transport,
    )


def _jira() -> httpx.Client:
    return _client(_site(), "ATLASSIAN_API_TOKEN")


def _bitbucket() -> httpx.Client:
    return _client("https://api.bitbucket.org", "BITBUCKET_API_TOKEN")


def _check(resp: httpx.Response) -> httpx.Response:
    if resp.is_error:
        raise RuntimeError(
            f"{resp.request.method} {resp.request.url.path} failed with "
            f"{resp.status_code}: {resp.text[:300]}"
        )
    return resp


# ------------------------------------------------------------- Jira descriptions
def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def _paragraph(text: str) -> dict:
    return {"type": "paragraph", "content": [_text(text)]}


def _heading(text: str) -> dict:
    return {"type": "heading", "attrs": {"level": 3}, "content": [_text(text)]}


def _code_block(code: str, language: str) -> dict:
    return {"type": "codeBlock", "attrs": {"language": language}, "content": [_text(code)]}


def ticket_to_adf(ticket: dict) -> dict:
    """Build the Jira description (Atlassian Document Format) for a ticket dict."""
    content = [
        _paragraph(part.strip())
        for part in ticket.get("description", "").split("\n\n")
        if part.strip()
    ]
    criteria = ticket.get("acceptance_criteria") or []
    if criteria:
        content.append(_heading(CRITERIA_HEADING))
        content.append({
            "type": "bulletList",
            "content": [{"type": "listItem", "content": [_paragraph(c)]} for c in criteria],
        })
    if ticket.get("flowchart_mermaid"):
        content.append(_heading(FLOWCHART_HEADING))
        content.append(_code_block(ticket["flowchart_mermaid"], "mermaid"))
    spec = {field: ticket[field] for field in SPEC_FIELDS if field in ticket}
    content.append(_heading(SPEC_HEADING))
    content.append(_code_block(json.dumps(spec, indent=2), "json"))
    return {"type": "doc", "version": 1, "content": content}


def _plain_text(node: dict) -> str:
    if node.get("type") == "text":
        return node.get("text", "")
    if node.get("type") == "hardBreak":
        return "\n"
    return "".join(_plain_text(child) for child in node.get("content", []))


def adf_to_ticket_fields(doc: dict | None) -> dict:
    """Read a Jira description back into description, criteria, flowchart and spec fields."""
    description: list[str] = []
    criteria: list[str] = []
    flowchart = ""
    spec: dict = {}
    section = None
    for node in (doc or {}).get("content", []):
        kind = node.get("type")
        if kind == "heading":
            section = _plain_text(node).strip()
        elif kind == "paragraph" and section is None:
            text = _plain_text(node).strip()
            if text:
                description.append(text)
        elif kind in ("bulletList", "orderedList") and section == CRITERIA_HEADING:
            criteria += [_plain_text(item).strip() for item in node.get("content", [])]
        elif kind == "codeBlock":
            language = (node.get("attrs") or {}).get("language")
            code = _plain_text(node)
            if language == "mermaid" or section == FLOWCHART_HEADING:
                flowchart = code
            elif section == SPEC_HEADING:
                spec = json.loads(code)
    fields = {
        "description": "\n\n".join(description),
        "acceptance_criteria": criteria,
        "flowchart_mermaid": flowchart,
    }
    fields.update({k: spec[k] for k in SPEC_FIELDS if k in spec})
    return fields


def _issue_to_ticket(issue: dict) -> dict:
    fields = issue["fields"]
    labels = fields.get("labels") or []
    ticket = {
        "key": issue["key"],
        "summary": fields.get("summary", ""),
        "issue_type": (fields.get("issuetype") or {}).get("name", ""),
        "status": READY_STATUS if READY_LABEL in labels else (fields.get("status") or {}).get("name", ""),
        "url": f"{_site()}/browse/{issue['key']}",
    }
    ticket.update(adf_to_ticket_fields(fields.get("description")))
    return ticket


# -------------------------------------------------------------------------- Jira
def get_jira_issue(key: str) -> dict:
    """Return the Jira issue for ``key`` (e.g. 'KAN-1') in the mock ticket shape."""
    with _jira() as client:
        resp = client.get(
            f"/rest/api/3/issue/{key}",
            params={"fields": "summary,status,labels,issuetype,description"},
        )
        if resp.status_code == 404:
            raise KeyError(f"Jira issue not found: {key}")
        return _issue_to_ticket(_check(resp).json())


def search_jira(status: str | None = None) -> list[dict]:
    """Return summaries of the project's issues, optionally filtered by status."""
    jql = f'project = "{_env("JIRA_PROJECT_KEY")}"'
    if status == READY_STATUS:
        jql += f' AND labels = "{READY_LABEL}"'
    elif status:
        jql += f' AND status = "{status}"'
    jql += " ORDER BY key ASC"
    results = []
    with _jira() as client:
        token = None
        while True:
            params = {"jql": jql, "fields": "summary,status,labels,issuetype,description",
                      "maxResults": 50}
            if token:
                params["nextPageToken"] = token
            page = _check(client.get("/rest/api/3/search/jql", params=params)).json()
            for issue in page.get("issues", []):
                ticket = _issue_to_ticket(issue)
                results.append({
                    "key": ticket["key"],
                    "summary": ticket["summary"],
                    "status": ticket["status"],
                    "target_function": ticket.get("target_function"),
                })
            token = page.get("nextPageToken")
            if page.get("isLast", True) or not token:
                break
    return results


def find_issue_by_label(label: str) -> str | None:
    """Return the key of the project's issue carrying ``label``, if any."""
    jql = f'project = "{_env("JIRA_PROJECT_KEY")}" AND labels = "{label}"'
    with _jira() as client:
        page = _check(client.get("/rest/api/3/search/jql",
                                 params={"jql": jql, "fields": "summary", "maxResults": 1})).json()
    issues = page.get("issues", [])
    return issues[0]["key"] if issues else None


def create_jira_issue(ticket: dict, labels: list[str]) -> str:
    """Create a Story from a ticket dict and return its key."""
    payload = {"fields": {
        "project": {"key": _env("JIRA_PROJECT_KEY")},
        "issuetype": {"name": ticket.get("issue_type") or "Story"},
        "summary": ticket["summary"],
        "description": ticket_to_adf(ticket),
        "labels": labels,
    }}
    with _jira() as client:
        return _check(client.post("/rest/api/3/issue", json=payload)).json()["key"]


# --------------------------------------------------------------------- Bitbucket
def _repo_path() -> str:
    return f"/2.0/repositories/{_env('BITBUCKET_WORKSPACE')}/{_env('BITBUCKET_REPO')}"


def _safe_path(repo_path: str) -> str:
    parts = repo_path.replace("\\", "/").split("/")
    if repo_path.startswith(("/", "\\")) or ".." in parts or not repo_path.strip():
        raise ValueError(f"path escapes repository: {repo_path}")
    return "/".join(parts)


def get_bitbucket_file(repo_path: str) -> str:
    """Return the text of a file on the configured branch, e.g. 'sut/provisioning.py'."""
    path = _safe_path(repo_path)
    branch = os.getenv("BITBUCKET_BRANCH", "main")
    with _bitbucket() as client:
        resp = client.get(f"{_repo_path()}/src/{branch}/{path}")
        if resp.status_code == 404:
            raise FileNotFoundError(f"file not found in repo: {repo_path}")
        return _check(resp).text


def put_bitbucket_file(repo_path: str, content: str, message: str) -> None:
    """Commit one file to the configured branch (creates the branch in an empty repo)."""
    path = _safe_path(repo_path)
    with _bitbucket() as client:
        _check(client.post(
            f"{_repo_path()}/src",
            data={"message": message, "branch": os.getenv("BITBUCKET_BRANCH", "main")},
            files={path: (path.rsplit("/", 1)[-1], content.encode("utf-8"))},
        ))


# -------------------------------------------------------------------- Confluence
_INLINE = [
    (re.compile(r"\*\*(.+?)\*\*"), r"<strong>\1</strong>"),
    (re.compile(r"`(.+?)`"), r"<code>\1</code>"),
    (re.compile(r"(?<!\w)_(.+?)_(?!\w)"), r"<em>\1</em>"),
]


def _inline(text: str) -> str:
    text = html.escape(text, quote=False)
    for pattern, repl in _INLINE:
        text = pattern.sub(repl, text)
    return text


def markdown_to_storage(markdown: str) -> str:
    """Convert the report markdown build_report writes into Confluence storage format.

    Handles exactly what the report uses: # and ## headings, '- ' lists, pipe
    tables, paragraphs, and **bold**, `code` and _italic_ inline. All text is
    escaped, so the output is well-formed XHTML whatever the LLM summary says.
    """
    out: list[str] = []
    paragraph: list[str] = []
    items: list[str] = []
    rows: list[list[str]] = []

    def flush() -> None:
        if paragraph:
            out.append(f"<p>{_inline(' '.join(paragraph))}</p>")
            paragraph.clear()
        if items:
            out.append("<ul>" + "".join(f"<li>{_inline(i)}</li>" for i in items) + "</ul>")
            items.clear()
        if rows:
            header, *body = rows
            html_rows = ["<tr>" + "".join(f"<th>{_inline(c)}</th>" for c in header) + "</tr>"]
            html_rows += ["<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in row) + "</tr>"
                          for row in body]
            out.append("<table><tbody>" + "".join(html_rows) + "</tbody></table>")
            rows.clear()

    for raw in markdown.splitlines():
        line = raw.rstrip()
        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if not line.strip():
            flush()
        elif heading:
            flush()
            level = len(heading.group(1))
            out.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
        elif line.startswith("- "):
            if paragraph or rows:
                flush()
            items.append(line[2:])
        elif line.startswith("|"):
            if paragraph or items:
                flush()
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if not all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                rows.append(cells)
        else:
            if items or rows:
                flush()
            paragraph.append(line.strip())
    flush()
    return "".join(out)


def _wiki() -> httpx.Client:
    return _client(f"{_site()}/wiki", "ATLASSIAN_API_TOKEN")


def _space(client: httpx.Client) -> dict:
    key = _env("CONFLUENCE_SPACE_KEY")
    results = _check(client.get("/api/v2/spaces", params={"keys": key})).json().get("results", [])
    if not results:
        raise RuntimeError(f"Confluence space not found: {key}")
    return results[0]


def _find_page(client: httpx.Client, space_id: str, title: str) -> dict | None:
    resp = _check(client.get("/api/v2/pages", params={"space-id": space_id, "title": title}))
    results = resp.json().get("results", [])
    return results[0] if results else None


def _record(page: dict) -> dict:
    return {
        "id": page["id"],
        "title": page["title"],
        "version": (page.get("version") or {}).get("number"),
        "url": f"{_site()}/wiki{page.get('_links', {}).get('webui', '')}",
    }


def _create_page(client: httpx.Client, space_id: str, parent_id: str | None,
                 title: str, storage: str) -> dict:
    payload = {"spaceId": space_id, "status": "current", "title": title,
               "body": {"representation": "storage", "value": storage}}
    if parent_id:
        payload["parentId"] = parent_id
    return _check(client.post("/api/v2/pages", json=payload)).json()


def _reports_parent(client: httpx.Client, space: dict) -> str:
    page = _find_page(client, space["id"], REPORTS_PARENT_TITLE)
    if page is None:
        page = _create_page(
            client, space["id"], space.get("homepageId"), REPORTS_PARENT_TITLE,
            "<p>Test reports published by TestForge. Each child page is one ticket's latest run.</p>",
        )
    return page["id"]


def get_confluence_page(page_id: str) -> dict:
    with _wiki() as client:
        resp = client.get(f"/api/v2/pages/{page_id}", params={"body-format": "storage"})
        if resp.status_code == 404:
            raise KeyError(f"Confluence page not found: {page_id}")
        page = _check(resp).json()
    record = _record(page)
    record["body"] = ((page.get("body") or {}).get("storage") or {}).get("value", "")
    return record


def publish_confluence_page(title: str, body: str, parent_id: str = "TEST-HOME") -> dict:
    """Create or update the report page ``title`` from markdown ``body``.

    Pages go under "Automated Test Reports" unless ``parent_id`` is a numeric
    Confluence page id. Publishing the same title again adds a new version of
    that page instead of a duplicate.
    """
    storage = markdown_to_storage(body)
    with _wiki() as client:
        space = _space(client)
        existing = _find_page(client, space["id"], title)
        if existing is None:
            parent = parent_id if parent_id.isdigit() else _reports_parent(client, space)
            page = _create_page(client, space["id"], parent, title, storage)
        else:
            current = _check(client.get(f"/api/v2/pages/{existing['id']}")).json()
            payload = {
                "id": existing["id"], "status": "current", "title": title,
                "body": {"representation": "storage", "value": storage},
                "version": {"number": current["version"]["number"] + 1,
                            "message": "New TestForge run"},
            }
            page = _check(client.put(f"/api/v2/pages/{existing['id']}", json=payload)).json()
    return _record(page)
