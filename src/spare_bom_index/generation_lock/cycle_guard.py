"""Directed cycle detection and safe substitution chain resolution for rail spare BOM graphs."""

from __future__ import annotations

from collections import deque
from typing import Iterable, Mapping, Sequence

from spare_bom_index.generation_lock.contracts import (
    CycleCheckResult,
    SubstitutionCycleError,
    SubstitutionEdge,
)


def normalize_edges_through_closure(
    edges: Iterable[SubstitutionEdge],
    alias_map: Mapping[str, str] | None = None,
) -> list[SubstitutionEdge]:
    """Fold edge endpoints onto generation alias-closure identities.

    Parent-generation edges may still be keyed by the pre-promotion canonical code
    while the new generation's high-priority prefix aliases re-elect a different
    representative. Normalizing every merged endpoint through the persisted
    ``alias -> canonical`` closure makes cross-generation cycles that only close
    after alias normalization visible to the DFS. The pointer walk is guarded
    against malformed closure cycles.
    """
    closure = {
        str(key).strip().upper(): str(value).strip().upper()
        for key, value in (alias_map or {}).items()
        if str(key).strip()
    }

    def _resolve(code: str) -> str:
        curr = str(code or "").strip().upper()
        seen: set[str] = set()
        while curr in closure and curr not in seen:
            seen.add(curr)
            nxt = closure[curr]
            if not nxt or nxt == curr:
                break
            curr = nxt
        return curr

    normalized: list[SubstitutionEdge] = []
    for edge in edges:
        src = _resolve(edge.source_drawing)
        dst = _resolve(edge.replacement_drawing)
        normalized.append(
            SubstitutionEdge(source_drawing=src, replacement_drawing=dst, reason=edge.reason)
        )
    return normalized


def merge_substitution_edges(
    base_edges: Iterable[SubstitutionEdge],
    delta_edges: Iterable[SubstitutionEdge],
) -> list[SubstitutionEdge]:
    """Merge parent generation edges with incremental delta edges deterministically."""
    edge_map: dict[tuple[str, str], SubstitutionEdge] = {}
    for edge in base_edges:
        key = (edge.source_drawing, edge.replacement_drawing)
        edge_map[key] = edge
    for edge in delta_edges:
        key = (edge.source_drawing, edge.replacement_drawing)
        edge_map[key] = edge
    return [edge_map[k] for k in sorted(edge_map)]


def inspect_substitution_graph(edges: Sequence[SubstitutionEdge]) -> CycleCheckResult:
    """Run deterministic DFS 3-color cycle detection and Kahn topological sort on BOM edges."""
    adjacency: dict[str, list[str]] = {}
    in_degree: dict[str, int] = {}
    nodes: set[str] = set()

    for edge in edges:
        src = edge.source_drawing.strip().upper()
        dst = edge.replacement_drawing.strip().upper()
        if not src or not dst:
            continue
        nodes.add(src)
        nodes.add(dst)
        adjacency.setdefault(src, [])
        if dst not in adjacency[src]:
            adjacency[src].append(dst)
            in_degree[dst] = in_degree.get(dst, 0) + 1
        in_degree.setdefault(src, in_degree.get(src, 0))

    for src in adjacency:
        adjacency[src].sort()

    color: dict[str, int] = {node: 0 for node in sorted(nodes)}
    path_stack: list[str] = []
    seen_cycles: set[tuple[str, ...]] = set()
    cycle_paths: list[tuple[str, ...]] = []

    def _canonical_cycle_signature(cycle: tuple[str, ...]) -> tuple[str, ...]:
        core = cycle[:-1]
        if not core:
            return cycle
        min_idx = min(range(len(core)), key=lambda i: core[i])
        rotated = core[min_idx:] + core[:min_idx]
        return rotated + (rotated[0],)

    def _dfs(node: str) -> None:
        color[node] = 1
        path_stack.append(node)
        for nxt in adjacency.get(node, ()):
            nxt_state = color.get(nxt, 0)
            if nxt_state == 1:
                idx = path_stack.index(nxt)
                raw_cycle = tuple(path_stack[idx:] + [nxt])
                sig = _canonical_cycle_signature(raw_cycle)
                if sig not in seen_cycles:
                    seen_cycles.add(sig)
                    cycle_paths.append(sig)
            elif nxt_state == 0:
                _dfs(nxt)
        path_stack.pop()
        color[node] = 2

    for node in sorted(nodes):
        if color[node] == 0:
            _dfs(node)

    if cycle_paths:
        cycle_paths.sort()
        return CycleCheckResult(
            acyclic=False,
            cycle_paths=tuple(cycle_paths),
            topological_order=(),
            edge_count=len(edges),
            node_count=len(nodes),
        )

    queue: deque[str] = deque(sorted(n for n in nodes if in_degree.get(n, 0) == 0))
    topo: list[str] = []
    deg_copy = dict(in_degree)
    while queue:
        curr = queue.popleft()
        topo.append(curr)
        for nxt in adjacency.get(curr, ()):
            deg_copy[nxt] = deg_copy.get(nxt, 0) - 1
            if deg_copy[nxt] == 0:
                queue.append(nxt)
        queue = deque(sorted(queue))

    return CycleCheckResult(
        acyclic=True,
        cycle_paths=(),
        topological_order=tuple(topo),
        edge_count=len(edges),
        node_count=len(nodes),
    )


def resolve_substitution_chain(
    start_drawing: str,
    edges: Sequence[SubstitutionEdge],
) -> tuple[str, ...]:
    """Resolve the chain of replacements for a drawing after guaranteeing graph acyclicity."""
    check = inspect_substitution_graph(edges)
    if not check.acyclic:
        raise SubstitutionCycleError(check.cycle_paths)

    adjacency: dict[str, list[str]] = {}
    for edge in edges:
        adjacency.setdefault(edge.source_drawing, []).append(edge.replacement_drawing)
    for key in adjacency:
        adjacency[key].sort()

    curr = start_drawing.strip().upper()
    chain = [curr]
    visited = {curr}
    while curr in adjacency and adjacency[curr]:
        nxt = adjacency[curr][0]
        if nxt in visited:
            raise SubstitutionCycleError(((curr, nxt),))
        chain.append(nxt)
        visited.add(nxt)
        curr = nxt
    return tuple(chain)
