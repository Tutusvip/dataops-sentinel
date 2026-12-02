"""SEC_* rules: access control and public exposure."""

from __future__ import annotations

from collections.abc import Iterator

from sentinel.models import Category, Severity, Snapshot
from sentinel.profile.schema import Profile
from sentinel.rules.base import Hit, qi, qn, rule


@rule(
    "SEC_PUBLIC_GRANT",
    Category.SEC,
    Severity.HIGH,
    "PUBLIC grants leak data to any login role; revoke and grant explicitly.",
)
def public_grant(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for grant in snap.grants:
        if grant.grantee == "PUBLIC":
            # Determine the keyword for REVOKE
            kw = "TABLE" if grant.object_kind in ("table", "view", "matview") else "SEQUENCE"

            # Split object_fqn to get schema and name, handling quoted identifiers
            parts = grant.object_fqn.split(".", 1)
            if len(parts) == 2:
                schema, name = parts
            else:
                schema = "public"
                name = grant.object_fqn

            # Try to get the full qualified name from snapshot if it has quotes
            table_obj = snap.table(grant.object_fqn)
            if table_obj:
                qname = qn(table_obj.schema, table_obj.name)
            else:
                qname = qn(schema, name)

            fix_sql = f"REVOKE ALL ON {kw} {qname} FROM PUBLIC;"
            yield Hit(grant.object_kind, grant.object_fqn, f"PUBLIC has {grant.privileges}", fix_sql)


@rule(
    "SEC_SUPERUSER_ROLE",
    Category.SEC,
    Severity.MEDIUM,
    "Superuser login roles bypass all permissions; keep only one break-glass account.",
)
def superuser_role(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    supers = [r for r in snap.roles if r.superuser and r.can_login]
    if len(supers) < 2:
        return  # a single login superuser is the recommended break-glass account
    for role in supers:
        fix_sql = f"ALTER ROLE {qi(role.name)} NOSUPERUSER;  -- keep one break-glass superuser"
        yield Hit("role", role.name, "login role with SUPERUSER", fix_sql)
