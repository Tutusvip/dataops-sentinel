"""Example plugin used by tests: flags tables whose name starts with tmp_."""

from sentinel.models import Category, Severity
from sentinel.rules.base import Hit, rule


@rule("ACME_NO_TMP_TABLES", Category.CUSTOM, Severity.LOW, "Temporary tables must not live in production schemas.")
def no_tmp_tables(snap, profile):
    for t in snap.tables:
        if t.name.startswith("tmp_"):
            yield Hit(t.kind, t.fqn, "temporary table in production schema")
