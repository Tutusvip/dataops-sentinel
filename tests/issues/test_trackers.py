import json

import httpx
import pytest
from factories import make_profile

from sentinel.errors import SentinelError
from sentinel.issues.consolidate import IssueDraft
from sentinel.issues.trackers import GitHubClient, JiraClient, adf, make_tracker

DRAFT = IssueDraft("STR_NO_PK", "HIGH", "sentinel-abcdef12-str_no_pk", "[Sentinel] STR_NO_PK: 1 object(s) in db", "body\n```sql\nSELECT 1;\n```", 1)


def test_jira_find_create_comment() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, json.loads(request.content or b"{}")))
        if request.url.path == "/rest/api/3/search/jql":
            return httpx.Response(200, json={"issues": []})
        if request.url.path == "/rest/api/3/issue":
            return httpx.Response(201, json={"key": "DATA-7"})
        return httpx.Response(201, json={})

    client = JiraClient("https://acme.atlassian.net", "DATA", "Task", "me@acme.com", "secret-token", transport=httpx.MockTransport(handler))
    assert client.find_open(DRAFT.label) is None
    assert client.create(DRAFT) == "DATA-7"
    client.comment("DATA-7", "still failing")
    method, path, body = calls[0]
    assert body["jql"] == 'project = "DATA" AND labels = "sentinel-abcdef12-str_no_pk" AND statusCategory != Done'
    fields = calls[1][2]["fields"]
    assert fields["labels"] == ["sentinel-abcdef12-str_no_pk", "sentinel"]
    assert fields["description"]["type"] == "doc"
    assert calls[2][1] == "/rest/api/3/issue/DATA-7/comment"


def test_adf_turns_fences_into_code_blocks_and_lines_into_plain_text() -> None:
    doc = adf("line one\n```sql\nSELECT 1;\n```\n<b>x</b>")
    kinds = [node["type"] for node in doc["content"]]
    assert kinds == ["paragraph", "codeBlock", "paragraph"]
    assert doc["content"][1]["content"][0]["text"] == "SELECT 1;"
    assert doc["content"][2]["content"][0]["text"] == "<b>x</b>"


def test_github_find_existing_and_comment() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("authorization")))
        if request.url.path == "/search/issues":
            assert 'label:"sentinel-abcdef12-str_no_pk"' in request.url.params["q"]
            return httpx.Response(200, json={"items": [{"number": 34}]})
        return httpx.Response(201, json={"number": 34})

    client = GitHubClient("acme/data", "ghp_secret", transport=httpx.MockTransport(handler))
    assert client.find_open(DRAFT.label) == "#34"
    client.comment("#34", "still failing")
    assert seen[1][1] == "/repos/acme/data/issues/34/comments"
    assert seen[0][2] == "Bearer ghp_secret"


@pytest.mark.parametrize(("status", "hint"), [(401, "token"), (404, "sentinel.yaml"), (502, "try again")])
def test_http_errors_are_instructive_and_never_leak_the_token(status: int, hint: str) -> None:
    client = GitHubClient("acme/data", "ghp_secret", transport=httpx.MockTransport(lambda r: httpx.Response(status, text="ghp_secret echoed")))
    with pytest.raises(SentinelError) as err:
        client.find_open(DRAFT.label)
    assert str(status) in str(err.value) and hint in str(err.value)
    assert "ghp_secret" not in str(err.value)


def test_network_errors_are_instructive() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("dns failure")

    client = JiraClient("https://acme.atlassian.net", "DATA", "Task", "me", "tok", transport=httpx.MockTransport(boom))
    with pytest.raises(SentinelError, match="cannot reach jira"):
        client.find_open("x")


def test_make_tracker_reads_credentials_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = make_profile({"issues": {"provider": "github", "github": {"repo": "acme/data"}}})
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with pytest.raises(SentinelError, match="set GITHUB_TOKEN"):
        make_tracker(profile)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    assert isinstance(make_tracker(profile), GitHubClient)
    with pytest.raises(SentinelError, match="issues.provider"):
        make_tracker(make_profile())


def test_adf_inner_shorter_fence_stays_inside_the_code_block() -> None:
    doc = adf("intro\n````sql\nSELECT 1;\n```\nSELECT 2;\n````\noutro")
    kinds = [node["type"] for node in doc["content"]]
    assert kinds == ["paragraph", "codeBlock", "paragraph"]
    assert doc["content"][1]["content"][0]["text"] == "SELECT 1;\n```\nSELECT 2;"


def test_adf_never_emits_empty_text_nodes() -> None:
    assert adf("```\n```")["content"] == []
    assert adf("   \n\n")["content"] == []


@pytest.mark.parametrize("payload", [[], {}])
def test_unexpected_shapes_are_instructive(payload: object) -> None:
    gh = GitHubClient("acme/data", "t", transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload)))
    jira = JiraClient("https://acme.atlassian.net", "DATA", "Task", "me", "t", transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload)))
    for call in (lambda: gh.find_open("x"), lambda: gh.create(DRAFT), lambda: jira.find_open("x"), lambda: jira.create(DRAFT)):
        with pytest.raises(SentinelError, match="unexpected response for .*check the URL and API version"):
            call()


@pytest.mark.parametrize("status", [400, 422])
def test_rejected_payload_hint(status: int) -> None:
    client = GitHubClient("acme/data", "t", transport=httpx.MockTransport(lambda r: httpx.Response(status, text="x")))
    with pytest.raises(SentinelError, match="payload was rejected; check issue_type/labels in sentinel.yaml or lower issues.max_objects"):
        client.create(DRAFT)


def test_clients_can_be_closed() -> None:
    client = GitHubClient("acme/data", "t", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    client.close()
    assert client._client.is_closed


def _gh_create(labels) -> GitHubClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"number": 9, "labels": labels})

    return GitHubClient("acme/data", "ghp_secret", transport=httpx.MockTransport(handler))


def test_github_create_detects_dropped_labels() -> None:
    with pytest.raises(SentinelError, match=r"created issue #9 but dropped its labels.*triage/push access to acme/data.*Close #9"):
        _gh_create([]).create(DRAFT)
    with pytest.raises(SentinelError, match="dropped its labels"):
        _gh_create([{"name": "sentinel"}]).create(DRAFT)
    assert _gh_create([{"name": "sentinel"}, {"name": DRAFT.label}]).create(DRAFT) == "#9"


@pytest.mark.parametrize("status", [400, 422])
def test_400_422_hint_depends_on_the_operation(status: int) -> None:
    def gh() -> GitHubClient:
        return GitHubClient("acme/data", "t", transport=httpx.MockTransport(lambda r: httpx.Response(status)))

    def jira() -> JiraClient:
        return JiraClient("https://a.net", "DATA", "Task", "me", "t", transport=httpx.MockTransport(lambda r: httpx.Response(status)))

    with pytest.raises(SentinelError, match="check project_key/repo and the label format"):
        gh().find_open("x")
    with pytest.raises(SentinelError, match="the payload was rejected"):
        gh().comment("#1", "t")
    with pytest.raises(SentinelError, match="the payload was rejected"):
        gh().create(DRAFT)
    with pytest.raises(SentinelError, match="check project_key/repo and the label format"):
        jira().find_open("x")
    with pytest.raises(SentinelError, match="the payload was rejected"):
        jira().create(DRAFT)


def test_adf_pipe_table_becomes_table_node() -> None:
    body = "\n".join(["intro", "| Object | Severity |", "| --- | --- |", "| app.a\\|b | HIGH |", "| app.c |  |", "", "after"])
    doc = adf(body)
    kinds = [node["type"] for node in doc["content"]]
    assert kinds == ["paragraph", "table", "paragraph"]
    rows = doc["content"][1]["content"]
    assert [r["type"] for r in rows] == ["tableRow"] * 3
    assert [c["type"] for c in rows[0]["content"]] == ["tableHeader", "tableHeader"]
    assert rows[0]["content"][0]["content"] == [{"type": "paragraph", "content": [{"type": "text", "text": "Object"}]}]
    assert [c["type"] for c in rows[1]["content"]] == ["tableCell", "tableCell"]
    assert rows[1]["content"][0]["content"][0]["content"][0]["text"] == "app.a|b"
    assert rows[2]["content"][1]["content"] == [{"type": "paragraph"}]


def _error_for(path: str, base: str = "https://api.github.com") -> str:
    client = GitHubClient("acme/search-api", "t", transport=httpx.MockTransport(lambda r: httpx.Response(422, json={})))
    with pytest.raises(SentinelError) as exc:
        client._request("GET", path)
    return str(exc.value)


def test_search_hint_only_for_search_endpoints() -> None:
    assert "search was rejected" not in _error_for("/repos/acme/search-api/issues")
    assert "search was rejected" in _error_for("/search/issues?q=x")
    jira = JiraClient("https://a.atlassian.net", "DATA", "Task", "e", "t", transport=httpx.MockTransport(lambda r: httpx.Response(400, json={})))
    with pytest.raises(SentinelError, match="search was rejected"):
        jira._request("POST", "/rest/api/3/search/jql")
