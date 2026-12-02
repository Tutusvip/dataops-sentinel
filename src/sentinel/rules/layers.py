"""LAY_* rules: layered architecture (schema + prefix per layer, allowed read direction)."""

from __future__ import annotations

from collections.abc import Iterator, Sequence

from sentinel.models import Category, Severity, Snapshot
from sentinel.profile.schema import Layer, Profile
from sentinel.rules.base import Hit, alter_kw, qi, qn, rename_table_sql, rule


def layer_of(schema: str, name: str, layers: Sequence[Layer]) -> Layer | None:
    """A prefix match wins; a layer without prefixes matches every object of its schema."""
    fallback: Layer | None = None
    for layer in layers:
        if layer.db_schema is not None and layer.db_schema != schema:
            continue
        if layer.prefix:
            if any(name.startswith(p) for p in layer.prefix):
                return layer
        elif fallback is None:
            fallback = layer
    return fallback


@rule(
    "LAY_PREFIX_MATCH",
    Category.LAY,
    Severity.MEDIUM,
    "Each layer has a schema and a name prefix; misplaced objects break the layered architecture contract.",
)
def prefix_match(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    layers = profile.layers
    for t in snap.tables:
        by_prefix = [layer for layer in layers if any(t.name.startswith(p) for p in layer.prefix)]
        wrong_schema = next((layer for layer in by_prefix if layer.db_schema not in (None, t.schema)), None)
        if wrong_schema is not None:
            yield Hit(
                t.kind,
                t.fqn,
                f"prefix of layer '{wrong_schema.name}' but schema is '{t.schema}' (expected '{wrong_schema.db_schema}')",
                f"ALTER {alter_kw(t)} {qn(t.schema, t.name)} SET SCHEMA {qi(wrong_schema.db_schema)};",
            )
            continue
        in_schema = [layer for layer in layers if layer.db_schema == t.schema]
        if in_schema and all(layer.prefix for layer in in_schema) and not any(layer in by_prefix for layer in in_schema):
            prefixes = sorted({p for layer in in_schema for p in layer.prefix})
            yield Hit(
                t.kind,
                t.fqn,
                f"schema '{t.schema}' requires prefix {'/'.join(prefixes)}",
                rename_table_sql(t, f"{prefixes[0]}{t.name}"),
            )


@rule(
    "LAY_DEPENDENCY_DIRECTION",
    Category.LAY,
    Severity.HIGH,
    "Layers may only read from the layers listed in reads_from; any other edge creates hidden coupling.",
)
def dependency_direction(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for d in snap.dependencies:
        source, target = snap.table(d.source), snap.table(d.target)
        if source is None or target is None:
            continue
        source_layer = layer_of(source.schema, source.name, profile.layers)
        target_layer = layer_of(target.schema, target.name, profile.layers)
        if source_layer is None or target_layer is None:
            continue  # unlayered objects are sources and may always be read
        if target_layer.name not in source_layer.reads_from:
            allowed = ", ".join(source_layer.reads_from) or "sources only"
            yield Hit(
                "dependency",
                f"{source.fqn}->{target.fqn}",
                f"layer {source_layer.name} reads {target_layer.name}; allowed: {allowed}",
            )


@rule(
    "LAY_ORPHAN",
    Category.LAY,
    Severity.INFO,
    "Objects in a layer that other layers consume, but that nothing reads, are likely dead code.",
)
def orphan(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    consumed = {target for layer in profile.layers for target in layer.reads_from if target != layer.name}
    read = {d.target for d in snap.dependencies}
    for t in snap.tables:
        layer = layer_of(t.schema, t.name, profile.layers)
        if layer is not None and layer.name in consumed and t.fqn not in read:
            yield Hit(t.kind, t.fqn, f"no object reads this {layer.name} object")


def _strongly_connected(edges: dict[str, list[str]]) -> Iterator[list[str]]:
    """Iterative Tarjan: yields every strongly connected component."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    counter = 0
    for root in sorted(edges):
        if root in index:
            continue
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        work = [(root, iter(edges[root]))]
        while work:
            node, children = work[-1]
            advanced = False
            for child in children:
                if child not in index:
                    index[child] = low[child] = counter
                    counter += 1
                    stack.append(child)
                    on_stack.add(child)
                    work.append((child, iter(edges[child])))
                    advanced = True
                    break
                if child in on_stack:
                    low[node] = min(low[node], index[child])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                component = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                yield component


@rule(
    "LAY_CYCLE",
    Category.LAY,
    Severity.HIGH,
    "Circular dependencies between objects make loads, refreshes and drops impossible to order safely.",
)
def cycle(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    edges: dict[str, list[str]] = {}
    self_loops: set[str] = set()
    for d in snap.dependencies:
        edges.setdefault(d.source, []).append(d.target)
        edges.setdefault(d.target, [])
        if d.source == d.target:
            self_loops.add(d.source)
    for component in _strongly_connected(edges):
        if len(component) > 1 or component[0] in self_loops:
            members = sorted(component)
            yield Hit("dependency", "cycle:" + ",".join(members), f"dependency cycle between {len(members)} objects", None)
