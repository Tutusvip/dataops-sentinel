from sentinel.issues.consolidate import IssueDraft
from sentinel.issues.sync import sync_issues


class FakeTracker:
    def __init__(self, existing: dict[str, str]) -> None:
        self.existing, self.created, self.comments = existing, [], []

    def find_open(self, label: str) -> str | None:
        return self.existing.get(label)

    def create(self, draft: IssueDraft) -> str:
        self.created.append(draft.label)
        return "NEW-1"

    def comment(self, key: str, text: str) -> None:
        self.comments.append((key, text))


def _draft(rule: str) -> IssueDraft:
    return IssueDraft(rule, "HIGH", f"sentinel-local-{rule.lower()}", f"[Sentinel] {rule}", "body", 3)


def test_dry_run_never_touches_the_tracker() -> None:
    results = sync_issues([_draft("STR_NO_PK")], None, apply=False, run_id=9, database="db")
    assert [(r.action, r.key) for r in results] == [("would-sync", None)]


def test_apply_creates_or_comments_by_label() -> None:
    tracker = FakeTracker({"sentinel-local-str_no_pk": "DATA-3"})
    results = sync_issues([_draft("STR_NO_PK"), _draft("STR_JSONB")], tracker, apply=True, run_id=9, database="db")
    assert [(r.action, r.key) for r in results] == [("commented", "DATA-3"), ("created", "NEW-1")]
    assert tracker.comments == [("DATA-3", "Sentinel run 9 on db: 3 object(s) still violate STR_NO_PK.")]
    assert tracker.created == ["sentinel-local-str_jsonb"]
