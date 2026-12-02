"""Jira and GitHub issue clients (httpx, sync). Never log or echo credentials or response bodies."""

from __future__ import annotations

import os
import re
from typing import Any, Protocol

import httpx

from sentinel.errors import SentinelError
from sentinel.issues.consolidate import IssueDraft
from sentinel.profile.schema import Profile


class IssueTracker(Protocol):
    def find_open(self, label: str) -> str | None: ...

    def create(self, draft: IssueDraft) -> str: ...

    def comment(self, key: str, text: str) -> None: ...

    def close(self) -> None: ...


_FENCE = re.compile(r"^\s*(`{3,})")


def _text_node(kind: str, text: str) -> dict[str, Any]:
    return {"type": kind, "content": [{"type": "text", "text": text}]}


_ROW = re.compile(r"^\s*\|.*\|\s*$")
_SEPARATOR = re.compile(r"^[\s:-]+$")
_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_SEARCH_PATHS = ("/rest/api/3/search/jql", "/search/issues")


def _cells(line: str) -> list[str]:
    inner = line.strip()[1:-1]
    return [c.strip().replace("\\|", "|") for c in _CELL_SPLIT.split(inner)]


def _table(rows: list[str]) -> dict[str, Any] | None:
    parsed = [_cells(r) for r in rows]
    parsed = [r for r in parsed if not all(_SEPARATOR.match(c) and c for c in r)]
    if len(parsed) < 2:
        return None
    out = []
    for i, row in enumerate(parsed):
        kind = "tableHeader" if i == 0 else "tableCell"
        cells = []
        for value in row:
            para: dict[str, Any] = {"type": "paragraph"}
            if value:
                para["content"] = [{"type": "text", "text": value}]
            cells.append({"type": kind, "content": [para]})
        out.append({"type": "tableRow", "content": cells})
    return {"type": "table", "content": out}


def adf(text: str) -> dict[str, Any]:
    """Atlassian Document Format: fenced blocks become codeBlocks, pipe-table runs become table nodes, other lines plain-text paragraphs.

    A block opened by N backticks closes only on a line of at least N backticks; empty nodes are skipped.
    """
    content: list[dict[str, Any]] = []
    code: list[str] | None = None
    fence = 0
    rows: list[str] = []

    def flush_table() -> None:
        table = _table(rows)
        if table:
            content.append(table)
        else:
            content.extend(_text_node("paragraph", r) for r in rows)
        rows.clear()

    def flush() -> None:
        body = "\n".join(code or [])
        if body.strip():
            content.append(_text_node("codeBlock", body))

    for line in text.splitlines():
        match = _FENCE.match(line)
        if code is None and _ROW.match(line):
            rows.append(line)
            continue
        if rows:
            flush_table()
        if code is None:
            if match:
                code, fence = [], len(match.group(1))
            elif line.strip():
                content.append(_text_node("paragraph", line))
        elif match and len(match.group(1)) >= fence and not line.strip().strip("`"):
            flush()
            code = None
        else:
            code.append(line)
    if rows:
        flush_table()
    if code is not None:
        flush()
    return {"type": "doc", "version": 1, "content": content}


class _Http:
    provider = ""
    token_env = ""

    def __init__(self, client: httpx.Client, token_env: str) -> None:
        self._client = client
        self.token_env = token_env

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self._client.request(method, path, **kwargs)
            response.raise_for_status()
            return response.json() if response.content else {}
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in (401, 403):
                hint = f"check the token in {self.token_env} and its permissions"
            elif status == 404:
                hint = "check the URL/project/repo in sentinel.yaml"
            elif status in (400, 422) and path.split("?", 1)[0] in _SEARCH_PATHS:
                hint = "the search was rejected; check project_key/repo and the label format in sentinel.yaml"
            elif status in (400, 422):
                hint = "the payload was rejected; check issue_type/labels in sentinel.yaml or lower issues.max_objects"
            else:
                hint = "try again later"
            raise SentinelError(f"{self.provider} API returned {status} for {method} {path}; {hint}") from None
        except httpx.RequestError as exc:
            raise SentinelError(f"cannot reach {self.provider} ({type(exc).__name__}); check the URL and network") from None
        except ValueError:
            raise SentinelError(f"{self.provider} API returned an unreadable response for {method} {path}; try again later") from None

    def _field(self, data: Any, key: str, method: str, path: str, kind: type | tuple[type, ...]) -> Any:
        value = data.get(key) if isinstance(data, dict) else None
        if not isinstance(value, kind) or isinstance(value, bool):
            raise SentinelError(
                f"{self.provider} API returned an unexpected response for {method} {path}; check the URL and API version"
            )
        return value

    def close(self) -> None:
        self._client.close()


class JiraClient(_Http):
    provider = "jira"

    def __init__(
        self,
        url: str,
        project_key: str,
        issue_type: str,
        email: str,
        token: str,
        transport: httpx.BaseTransport | None = None,
        token_env: str = "JIRA_API_TOKEN",
    ) -> None:
        super().__init__(httpx.Client(base_url=url, auth=(email, token), timeout=15, transport=transport), token_env)
        self.project_key, self.issue_type = project_key, issue_type

    def find_open(self, label: str) -> str | None:
        jql = f'project = "{self.project_key}" AND labels = "{label}" AND statusCategory != Done'
        path = "/rest/api/3/search/jql"
        data = self._request("POST", path, json={"jql": jql, "maxResults": 1, "fields": ["key"]})
        issues = self._field(data, "issues", "POST", path, list)
        if not issues:
            return None
        return str(self._field(issues[0], "key", "POST", path, str))

    def create(self, draft: IssueDraft) -> str:
        fields = {
            "project": {"key": self.project_key},
            "summary": draft.title,
            "issuetype": {"name": self.issue_type},
            "labels": [draft.label, "sentinel"],
            "description": adf(draft.body),
        }
        path = "/rest/api/3/issue"
        data = self._request("POST", path, json={"fields": fields})
        return str(self._field(data, "key", "POST", path, str))

    def comment(self, key: str, text: str) -> None:
        self._request("POST", f"/rest/api/3/issue/{key}/comment", json={"body": adf(text)})


class GitHubClient(_Http):
    provider = "github"

    def __init__(
        self,
        repo: str,
        token: str,
        api_url: str = "https://api.github.com",
        transport: httpx.BaseTransport | None = None,
        token_env: str = "GITHUB_TOKEN",
    ) -> None:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        super().__init__(httpx.Client(base_url=api_url, headers=headers, timeout=15, transport=transport), token_env)
        self.repo = repo

    def find_open(self, label: str) -> str | None:
        q = f'repo:{self.repo} is:issue is:open label:"{label}"'
        data = self._request("GET", "/search/issues", params={"q": q, "per_page": 1})
        items = self._field(data, "items", "GET", "/search/issues", list)
        if not items:
            return None
        return f"#{self._field(items[0], 'number', 'GET', '/search/issues', int)}"

    def create(self, draft: IssueDraft) -> str:
        payload = {"title": draft.title, "body": draft.body, "labels": [draft.label, "sentinel"]}
        path = f"/repos/{self.repo}/issues"
        data = self._request("POST", path, json=payload)
        number = self._field(data, "number", "POST", path, int)
        labels = data.get("labels")
        names = {item.get("name") for item in labels if isinstance(item, dict)} if isinstance(labels, list) else set()
        if draft.label not in names:
            raise SentinelError(
                f"github created issue #{number} but dropped its labels; the token needs triage/push access to "
                f"{self.repo}, otherwise every run creates a duplicate. Close #{number} and fix the token permissions"
            )
        return f"#{number}"

    def comment(self, key: str, text: str) -> None:
        self._request("POST", f"/repos/{self.repo}/issues/{key.lstrip('#')}/comments", json={"body": text})


def _env(name: str, provider: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SentinelError(f"set {name} to use issues.provider={provider}")
    return value


def make_tracker(profile: Profile, transport: httpx.BaseTransport | None = None) -> IssueTracker:
    cfg = profile.issues
    if cfg.provider == "jira":
        j = cfg.jira
        return JiraClient(
            j.url, j.project_key, j.issue_type, _env(j.email_env, "jira"), _env(j.token_env, "jira"),
            transport=transport, token_env=j.token_env,
        )
    if cfg.provider == "github":
        g = cfg.github
        return GitHubClient(g.repo, _env(g.token_env, "github"), g.api_url, transport=transport, token_env=g.token_env)
    raise SentinelError("set issues.provider to jira or github in sentinel.yaml")
