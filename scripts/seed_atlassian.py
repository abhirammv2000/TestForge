"""
One-time setup for running TestForge against a real Atlassian Cloud site.

  1. Commits sut/provisioning.py to the Bitbucket repo (skipped if it is already there and unchanged).
  2. Creates one Jira Story per ticket in data/jira/, labelled ready-for-test
     (skipped for a ticket that already has its tf-<key> label).

Safe to run again. Settings come from .env, see .env.example.

    python -m scripts.seed_atlassian
"""

from __future__ import annotations

import json
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

from mcp_server import atlassian_store as store  # noqa: E402  (reads .env values at call time)

SUT_PATH = "sut/provisioning.py"


def seed_bitbucket() -> None:
    local = (PROJECT_ROOT / SUT_PATH).read_text(encoding="utf-8")
    try:
        remote = store.get_bitbucket_file(SUT_PATH)
    except FileNotFoundError:
        remote = None
    if remote == local:
        print(f"Bitbucket: {SUT_PATH} already up to date")
        return
    store.put_bitbucket_file(SUT_PATH, local, f"Add {SUT_PATH}, the module TestForge tests")
    print(f"Bitbucket: committed {SUT_PATH}")


def seed_jira() -> None:
    for path in sorted((PROJECT_ROOT / "data" / "jira").glob("*.json")):
        ticket = json.loads(path.read_text(encoding="utf-8"))
        tag = f"tf-{ticket['key'].lower()}"
        key = store.find_issue_by_label(tag)
        if key:
            print(f"Jira: {ticket['key']} already exists as {key}")
            continue
        key = store.create_jira_issue(ticket, [store.READY_LABEL, "testforge", tag])
        print(f"Jira: created {key} from {ticket['key']} ({ticket['target_function']})")


if __name__ == "__main__":
    seed_bitbucket()
    seed_jira()
