"""Sync the DataOps Sentinel project backlog with Jira Cloud (sentinaldb.atlassian.net).

Credentials come only from the JIRA_EMAIL / JIRA_API_TOKEN environment variables
(user scope on Windows is read directly from the registry, so no restart is needed).
The token is never printed.

Usage:
  uv run python scripts/jira_sync.py check                 # read-only: project, issue types, statuses
  uv run python scripts/jira_sync.py plan                  # read-only: what import would create
  uv run python scripts/jira_sync.py import --apply        # create epics/tasks from the CSV (skips existing)
  uv run python scripts/jira_sync.py move KEY "Em análise" # transition one issue
  uv run python scripts/jira_sync.py list                  # read-only: issues by status
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from pathlib import Path

import httpx

SITE = "https://sentinaldb.atlassian.net"
PROJECT = os.environ.get("JIRA_PROJECT", "SCRUM")
CSV_PATH = Path(__file__).resolve().parent.parent / "docs" / "jira" / "sentinel-backlog.csv"
STATUS_MAP = {"To Do": "A fazer", "In Progress": "Em andamento", "Done": "Concluído"}
PRIORITY_MAP = {"High": "High", "Medium": "Medium", "Low": "Low"}


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value and sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                value = str(winreg.QueryValueEx(key, name)[0])
        except OSError:
            value = ""
    if not value:
        sys.exit(f"{name} is not set; run scripts/configurar-jira.ps1 first")
    return value


def client() -> httpx.Client:
    return httpx.Client(
        base_url=SITE,
        auth=(_env("JIRA_EMAIL"), _env("JIRA_API_TOKEN")),
        headers={"Accept": "application/json"},
        timeout=20,
    )


def _call(c: httpx.Client, method: str, path: str, **kw):
    r = c.request(method, path, **kw)
    if r.status_code >= 400:
        detail = r.text[:300].replace("\n", " ")
        sys.exit(f"Jira returned {r.status_code} for {method} {path}: {detail}")
    return r.json() if r.content else {}


def adf(text: str) -> dict:
    paras = [p for p in text.split("\n") if p.strip()]
    return {
        "type": "doc",
        "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": p}]} for p in paras]
        or [{"type": "paragraph", "content": [{"type": "text", "text": "-"}]}],
    }


def issue_types(c: httpx.Client) -> dict[str, dict]:
    meta = _call(c, "GET", f"/rest/api/3/issue/createmeta/{PROJECT}/issuetypes")
    return {t["name"]: t for t in meta.get("issueTypes", meta.get("values", []))}


def existing_summaries(c: httpx.Client) -> dict[str, str]:
    found: dict[str, str] = {}
    token = None
    while True:
        body = {"jql": f"project = {PROJECT}", "fields": ["summary"], "maxResults": 100}
        if token:
            body["nextPageToken"] = token
        page = _call(c, "POST", "/rest/api/3/search/jql", json=body)
        for it in page.get("issues", []):
            found[it["fields"]["summary"]] = it["key"]
        token = page.get("nextPageToken")
        if not token:
            return found


def load_rows() -> list[dict]:
    with CSV_PATH.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def cmd_check(c: httpx.Client) -> None:
    project = _call(c, "GET", f"/rest/api/3/project/{PROJECT}")
    print(f"project: {project['key']} - {project['name']} ({project.get('style', '?')})")
    print("issue types:", ", ".join(sorted(issue_types(c))))
    statuses = _call(c, "GET", f"/rest/api/3/project/{PROJECT}/statuses")
    names = sorted({s["name"] for t in statuses for s in t["statuses"]})
    print("statuses:", ", ".join(names))
    print("issues now:", len(existing_summaries(c)))


def _type_names(types: dict[str, dict]) -> tuple[str, str]:
    epic = next((n for n in ("Epic", "Épico") if n in types), None)
    task = next((n for n in ("Task", "Tarefa") if n in types), None)
    if not epic or not task:
        sys.exit(f"need Epic and Task issue types; project has: {', '.join(types)}")
    return epic, task


def cmd_plan(c: httpx.Client) -> list[dict]:
    rows = load_rows()
    have = existing_summaries(c)
    todo = [r for r in rows if r["Summary"] not in have]
    print(f"{len(rows)} rows in CSV; {len(rows) - len(todo)} already in Jira; {len(todo)} to create")
    for r in todo:
        print(f"  [{r['Issue Type']:<5}] {STATUS_MAP.get(r['Status'], r['Status']):<12} {r['Summary']}")
    return todo


def transition(c: httpx.Client, key: str, status: str) -> None:
    options = _call(c, "GET", f"/rest/api/3/issue/{key}/transitions")["transitions"]
    match = next((t for t in options if t["to"]["name"].lower() == status.lower() or t["name"].lower() == status.lower()), None)
    if not match:
        sys.exit(f"{key}: no transition to '{status}'; available: {', '.join(t['to']['name'] for t in options)}")
    _call(c, "POST", f"/rest/api/3/issue/{key}/transitions", json={"transition": {"id": match["id"]}})


def cmd_import(c: httpx.Client, apply: bool) -> None:
    todo = cmd_plan(c)
    if not apply:
        print("dry run: pass --apply to create these issues")
        return
    epic_t, task_t = _type_names(issue_types(c))
    keys = existing_summaries(c)
    by_id = {r["Issue Id"]: r for r in load_rows()}
    for r in sorted(todo, key=lambda r: r["Issue Type"] != "Epic"):
        fields = {
            "project": {"key": PROJECT},
            "summary": r["Summary"],
            "issuetype": {"name": epic_t if r["Issue Type"] == "Epic" else task_t},
            "description": adf(r["Description"]),
            "labels": [x for x in r["Labels"].split() if x],
        }
        if r["Priority"] in PRIORITY_MAP:
            fields["priority"] = {"name": PRIORITY_MAP[r["Priority"]]}
        parent = by_id.get(r["Parent"]) if r["Parent"] else None
        if parent and parent["Summary"] in keys:
            fields["parent"] = {"key": keys[parent["Summary"]]}
        try:
            created = _call(c, "POST", "/rest/api/3/issue", json={"fields": fields})
        except SystemExit as exc:
            if "priority" in str(exc):
                fields.pop("priority", None)
                created = _call(c, "POST", "/rest/api/3/issue", json={"fields": fields})
            else:
                raise
        key = created["key"]
        keys[r["Summary"]] = key
        target = STATUS_MAP.get(r["Status"])
        if target and target != "A fazer":
            transition(c, key, target)
        print(f"created {key}: {r['Summary']} -> {target}")


def cmd_list(c: httpx.Client) -> None:
    body = {"jql": f"project = {PROJECT} ORDER BY status, key", "fields": ["summary", "status", "issuetype"], "maxResults": 100}
    for it in _call(c, "POST", "/rest/api/3/search/jql", json=body).get("issues", []):
        f = it["fields"]
        print(f"{it['key']:<10} {f['status']['name']:<13} {f['issuetype']['name']:<7} {f['summary']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sub.add_parser("plan")
    sub.add_parser("list")
    imp = sub.add_parser("import")
    imp.add_argument("--apply", action="store_true")
    mv = sub.add_parser("move")
    mv.add_argument("key")
    mv.add_argument("status")
    args = parser.parse_args()
    with client() as c:
        if args.cmd == "check":
            cmd_check(c)
        elif args.cmd == "plan":
            cmd_plan(c)
        elif args.cmd == "list":
            cmd_list(c)
        elif args.cmd == "import":
            cmd_import(c, args.apply)
        elif args.cmd == "move":
            transition(c, args.key, args.status)
            print(f"{args.key} -> {args.status}")


if __name__ == "__main__":
    main()
