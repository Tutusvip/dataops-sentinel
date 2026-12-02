"""Built-in rule registry. Importing this package registers every built-in rule."""

from sentinel.rules import data, etl, layers, naming, operations, queries, security, structure  # noqa: F401  (registers DAT_*/ETL_*/LAY_*/NAM_*/QRY_*/STR_*/SEC_*/OPS_* rules)
from sentinel.rules.base import REGISTRY, Hit, RuleSpec, rule

__all__ = ["REGISTRY", "Hit", "RuleSpec", "rule"]
