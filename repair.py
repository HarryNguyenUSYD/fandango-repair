import argparse
import copy
import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from weakref import WeakKeyDictionary

from fandango import Fandango
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.concatenation import Concatenation
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.repetition import Repetition
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.tree import DerivationTree


RECOVERY_LABEL = "<recovery_bytes>"
RECOVERY_RULE = (
    "<replacement> ::= <recovery_bytes>\n"
    "<recovery_bytes> ::= rb'[\\x00-\\xff]'*"
)

_TIMINGS = {}
_TIMING_COUNTS = {}
_ACTIVE_TIMINGS = {}
_TIMING_LOCK = threading.Lock()
_TIMING_STARTED = None
_RECOVERY_FAN_CACHE = WeakKeyDictionary()
_GENERATION_FAN_CACHE = WeakKeyDictionary()
_TRACE_FILE = None
_TRACE_LOCK = threading.Lock()
_TRACE_STARTED = None


def _trace_path(binary: Path) -> Path:
    """Return the same per-case log path for either test suite."""
    project_root = Path(__file__).resolve().parent
    binary = binary.resolve()
    for suite_name in ("test_cases", "mini-test-cases"):
        try:
            case = binary.relative_to((project_root / suite_name).resolve()).parent
        except ValueError:
            continue
        if case != Path("."):
            return (project_root / "logs" / case).with_suffix(".log")
    return project_root / "logs" / f"{binary.stem}.log"


def _open_trace(binary: Path, fan_path: Path, timeout) -> Path:
    """Open a fresh JSON-lines trace for one repair invocation."""
    global _TRACE_FILE, _TRACE_STARTED

    path = _trace_path(binary)
    path.parent.mkdir(parents=True, exist_ok=True)
    _TRACE_FILE = path.open("w", encoding="utf-8", buffering=1)
    _TRACE_STARTED = time.perf_counter()
    _trace(
        "program_start",
        binary=str(binary.resolve()),
        fan=str(fan_path.resolve()),
        timeout_seconds=timeout,
        log=str(path),
    )
    return path


def _trace(event: str, **fields) -> None:
    """Append one best-effort structured event without affecting repair."""
    trace_file = _TRACE_FILE
    if trace_file is None:
        return
    elapsed = (
        time.perf_counter() - _TRACE_STARTED
        if _TRACE_STARTED is not None
        else 0.0
    )
    record = {"elapsed_seconds": round(elapsed, 6), "event": event, **fields}
    try:
        line = json.dumps(record, default=str, separators=(",", ":"))
        with _TRACE_LOCK:
            trace_file.write(line + "\n")
            trace_file.flush()
    except (OSError, ValueError):
        pass


def _close_trace() -> None:
    """Flush and close the active trace, if any."""
    global _TRACE_FILE

    with _TRACE_LOCK:
        trace_file = _TRACE_FILE
        _TRACE_FILE = None
        if trace_file is not None:
            try:
                trace_file.close()
            except OSError:
                pass


@contextmanager
def _measure(component):
    started = time.perf_counter()
    token = object()
    with _TIMING_LOCK:
        _ACTIVE_TIMINGS[token] = (component, started)
    try:
        yield
    finally:
        elapsed = time.perf_counter() - started
        with _TIMING_LOCK:
            _ACTIVE_TIMINGS.pop(token, None)
            _TIMINGS[component] = _TIMINGS.get(component, 0.0) + elapsed
            _TIMING_COUNTS[component] = _TIMING_COUNTS.get(component, 0) + 1


def _print_timings(status):
    now = time.perf_counter()
    total = now - _TIMING_STARTED
    with _TIMING_LOCK:
        timings = dict(_TIMINGS)
        counts = dict(_TIMING_COUNTS)
        active = tuple(_ACTIVE_TIMINGS.values())

    for component, started in active:
        timings[component] = timings.get(component, 0.0) + now - started
        counts[component] = counts.get(component, 0) + 1

    measured = sum(timings.values())
    if total > measured:
        timings["other"] = total - measured
        counts["other"] = 1

    ordered = sorted(timings.items(), key=lambda item: item[1], reverse=True)
    print(f"\nRepair timing ({status}, {total:.2f}s total):", flush=True)
    for component, seconds in ordered:
        percent = seconds / total * 100 if total else 0
        print(
            f"  {component}: {seconds:.2f}s ({percent:.1f}%, "
            f"{counts[component]} calls)",
            flush=True,
        )

    if ordered:
        slowest, seconds = ordered[0]
    else:
        slowest, seconds = "none", 0.0
    print(
        f"TIMING_SUMMARY status={status} total={total:.2f}s "
        f"slowest={slowest} slowest_seconds={seconds:.2f}s",
        flush=True,
    )
    _trace(
        "timing_summary",
        status=status,
        total_seconds=round(total, 6),
        slowest=slowest,
        slowest_seconds=round(seconds, 6),
        components={
            component: {
                "seconds": round(component_seconds, 6),
                "calls": counts[component],
            }
            for component, component_seconds in ordered
        },
    )


def _start_timeout(seconds):
    stopped = threading.Event()

    def watch():
        if not stopped.wait(seconds):
            _print_timings("timeout")
            _trace("program_end", status="timeout")
            _close_trace()
            os._exit(124)

    threading.Thread(target=watch, daemon=True).start()
    return stopped


@dataclass(frozen=True)
class ByteRange:
    start: int
    end: int


@dataclass(frozen=True)
class InvalidRegion:
    labels: tuple[str, ...]
    byte_range: ByteRange
    recovery_key: object = None


@dataclass(frozen=True)
class _RecoveryChoice:
    tree: object
    failing_labels: tuple[str, ...]
    recovery_node: object
    recovery_key: tuple
    confirmed_count: int
    following_component: object = None
    context_range: object = None


def compile_fan(specification: str, start_symbol=None) -> Fandango:
    """Compile .fan source and retain it for temporary recovery grammars."""
    fan = Fandango(
        specification,
        start_symbol=start_symbol,
        use_cache=False,
    )
    fan._repair_specification = specification
    return fan


def _clone_compiled_fan(fan: Fandango) -> Fandango:
    """Copy compiled grammar nodes without reparsing the specification."""
    clone = copy.copy(fan)
    grammar = copy.copy(fan.grammar)
    grammar.rules = {
        symbol: _clone_grammar_node(node)
        for symbol, node in fan.grammar.rules.items()
    }
    grammar.generators = dict(fan.grammar.generators)
    clone.grammar = grammar
    return clone


def _clone_grammar_node(node):
    clone = copy.copy(node)
    clone._settings = copy.deepcopy(node._settings)

    if isinstance(node, Concatenation):
        clone.nodes = [_clone_grammar_node(child) for child in node.nodes]
    elif isinstance(node, Alternative):
        clone.alternatives = [
            _clone_grammar_node(child)
            for child in node.alternatives
        ]
    elif isinstance(node, Repetition):
        clone.node = _clone_grammar_node(node.node)
    return clone


def parse_complete(fan: Fandango, data: bytes):
    """Return the first tree satisfying both grammar and constraints."""
    with _measure("complete_parse"):
        return next(fan.parse(data), None)


def _labels_in_node(node):
    if isinstance(node, NonTerminalNode):
        return [node.symbol.name()]
    if isinstance(node, (Concatenation, Alternative)):
        labels = []
        for child in node.children():
            labels.extend(_labels_in_node(child))
        return labels
    if isinstance(node, Repetition):
        return _labels_in_node(node.node)
    return []


def direct_child_labels(grammar, parent_label: str) -> tuple[str, ...]:
    """Return direct nonterminal references in their grammar order."""
    if parent_label not in grammar:
        return ()
    return tuple(_labels_in_node(grammar[parent_label]))


def _constraint_labels(constraint):
    labels = set()
    for search in constraint.get_symbols():
        for symbol in search.get_access_points(include_base=True):
            labels.add(symbol.name())
    return labels


def _ordered_components(grammar, parent_label):
    """Return top-level sequential nodes and their labels."""
    if parent_label not in grammar:
        return ()
    rule = grammar[parent_label]
    if isinstance(rule, Concatenation):
        nodes = rule.nodes
    elif isinstance(rule, (NonTerminalNode, Repetition)):
        nodes = [rule]
    else:
        return ()

    components = []
    for node in nodes:
        labels = tuple(_labels_in_node(node))
        if not labels:
            return ()
        components.append((node, labels))
    return tuple(components)


def _range_labels(components, start, end):
    return tuple(
        label
        for _, labels in components[start:end]
        for label in labels
    )


def create_recovery_fan(
    fan: Fandango,
    parent_label: str,
    components,
    wildcard_ranges,
    cache_tag=None,
) -> Fandango:
    """Return a grammar with at most two contiguous ranges wildcarded."""
    wildcard_ranges = tuple(tuple(item) for item in wildcard_ranges)
    if not 1 <= len(wildcard_ranges) <= 2:
        raise ValueError("a recovery probe requires one or two wildcard ranges")

    cache = _RECOVERY_FAN_CACHE.setdefault(fan, {})
    cache_key = (parent_label, wildcard_ranges, cache_tag)
    cached = cache.get(cache_key)
    if cached is not None:
        _trace(
            "recovery_grammar_cache_hit",
            parent_label=parent_label,
            wildcard_ranges=wildcard_ranges,
        )
        return cached

    _trace(
        "recovery_grammar_cache_miss",
        parent_label=parent_label,
        wildcard_ranges=wildcard_ranges,
    )

    recovery = _clone_compiled_fan(fan)
    wildcard = Fandango(
        RECOVERY_RULE,
        start_symbol="<replacement>",
        use_cache=False,
        use_stdlib=False,
    )

    recovery_labels = {}
    wildcard_nodes = {}
    for wildcard_index, (start, end) in enumerate(wildcard_ranges):
        if not 0 <= start < end <= len(components):
            raise ValueError(f"invalid wildcard range: {(start, end)}")
        recovery_label = f"<repair_recovery_bytes_{wildcard_index}>"
        recovery.grammar[recovery_label] = copy.deepcopy(
            wildcard.grammar[RECOVERY_LABEL]
        )
        wildcard_nodes[start] = (
            end,
            NonTerminal(recovery_label),
            recovery_label,
        )
        recovery_labels[recovery_label] = (wildcard_index, (start, end))

    probe_nodes = []
    index = 0
    while index < len(components):
        wildcard_details = wildcard_nodes.get(index)
        if wildcard_details is not None:
            end, symbol, _ = wildcard_details
            probe_nodes.append(
                NonTerminalNode(
                    symbol,
                    recovery.grammar.grammar_settings,
                )
            )
            index = end
            continue
        probe_nodes.append(copy.deepcopy(components[index][0]))
        index += 1

    recovery.grammar[parent_label] = Concatenation(
        probe_nodes,
        recovery.grammar.grammar_settings,
    )
    recovery.grammar.update_parser()
    recovery.start_symbol = parent_label
    recovery._recovery_labels = recovery_labels
    cache[cache_key] = recovery
    return recovery


def enumerate_recovery_trees(
    recovery_fan: Fandango,
    data: bytes,
    search_range: ByteRange,
):
    """Yield structurally complete recovery trees without retaining the forest."""
    region = data[search_range.start : search_range.end]
    trees = recovery_fan.grammar.parse_forest(
        region,
        start=recovery_fan.start_symbol,
        include_controlflow=True,
    )
    while True:
        with _measure("recovery_parse_forest"):
            try:
                tree = next(trees)
            except StopIteration:
                return
        with _measure("recovery_tree_collapse"):
            collapsed = _collapse_recovery_tree(tree)
        yield collapsed


def _collapse_recovery_tree(tree):
    """Collapse control-flow nodes while expanding shared forest nodes per edge."""
    pending = [(tree, False)]
    built = []

    while pending:
        node, expanded = pending.pop()
        if not expanded:
            pending.append((node, True))
            pending.extend((child, False) for child in reversed(node.children))
            continue

        child_count = len(node.children)
        if child_count:
            child_groups = built[-child_count:]
            del built[-child_count:]
            children = [child for group in child_groups for child in group]
        else:
            children = []

        if (
            node.symbol.is_non_terminal
            and node.symbol.name().startswith("<__")
        ):
            built.append(children)
            continue

        built.append(
            [
                DerivationTree(
                    node.symbol,
                    children=children,
                    sources=node.sources,
                    read_only=node.read_only,
                    recipient=node.recipient,
                    sender=node.sender,
                    origin_repetitions=node.origin_repetitions,
                )
            ]
        )

    if len(built) != 1 or len(built[0]) != 1:
        raise ValueError("recovery forest did not collapse to one root")
    return built[0][0]


def _walk_spans(tree, start=0, spans=None):
    if spans is None:
        spans = {}

    node_start = start
    children = tree.children
    if children:
        for child in children:
            start = _walk_spans(child, start, spans)
    else:
        start += len(bytes(tree))

    spans[id(tree)] = ByteRange(node_start, start)
    return start


def _tree_spans(tree):
    spans = {}
    _walk_spans(tree, 0, spans)
    return spans


def _find_recovery_nodes(tree, recovery_labels):
    """Return recovery nodes in their original child order."""
    found = []
    pending = [tree]
    while pending:
        node = pending.pop()
        if node.symbol.is_non_terminal:
            details = recovery_labels.get(node.symbol.name())
            if details is not None:
                found.append((*details, node))
        pending.extend(reversed(node.children))
    return tuple(sorted(found, key=lambda item: item[0]))


def wildcard_byte_range(
    recovery_tree,
    recovery_node,
    absolute_start: int,
) -> ByteRange:
    spans = _tree_spans(recovery_tree)
    wildcard_span = spans.get(id(recovery_node))
    if wildcard_span is None:
        raise ValueError("recovery tree contains no wildcard bytes")
    return ByteRange(
        absolute_start + wildcard_span.start,
        absolute_start + wildcard_span.end,
    )


def _synchronization_ranges(failing_index, anchor_index, component_count):
    """Wildcard the damaged interval and the suffix after its anchor."""
    ranges = [(failing_index, anchor_index)]
    if anchor_index + 1 < component_count:
        ranges.append((anchor_index + 1, component_count))
    return tuple(ranges)


def _run_recovery_probe(
    fan,
    parent_label,
    components,
    data,
    parent_range,
    wildcard_ranges,
    cache_tag=None,
):
    wildcarded = tuple(
        label
        for start, end in wildcard_ranges
        for label in _range_labels(components, start, end)
    )
    selected = set(range(len(wildcard_ranges)))
    candidate_started = time.perf_counter()
    trees_seen = 0
    shape_rejections = 0
    _trace(
        "recovery_candidate_start",
        parent_label=parent_label,
        wildcard_ranges=wildcard_ranges,
        wildcarded_labels=wildcarded,
        constraint_mode="deferred_until_complete_parse",
        deferred_constraints=len(fan.constraints),
    )

    with _measure("recovery_grammar_setup"):
        recovery = create_recovery_fan(
            fan,
            parent_label,
            components,
            wildcard_ranges,
            cache_tag,
        )

    for tree in enumerate_recovery_trees(recovery, data, parent_range):
        trees_seen += 1
        with _measure("recovery_tree_evaluation"):
            found = _find_recovery_nodes(tree, recovery._recovery_labels)
            if {item[0] for item in found} != selected:
                shape_rejections += 1
                continue

            _trace(
                "recovery_candidate_accepted",
                parent_label=parent_label,
                wildcard_ranges=wildcard_ranges,
                wildcarded_labels=wildcarded,
                trees_seen=trees_seen,
                shape_rejections=shape_rejections,
                elapsed_seconds=round(
                    time.perf_counter() - candidate_started,
                    6,
                ),
            )
            return tree, tuple(item[2] for item in found)

    _trace(
        "recovery_candidate_rejected",
        parent_label=parent_label,
        wildcard_ranges=wildcard_ranges,
        wildcarded_labels=wildcarded,
        trees_seen=trees_seen,
        shape_rejections=shape_rejections,
        elapsed_seconds=round(time.perf_counter() - candidate_started, 6),
    )
    return None


def _best_component_recovery(
    fan: Fandango,
    parent_label: str,
    components,
    data: bytes,
    parent_range: ByteRange,
    excluded_candidates=(),
    cache_tag=None,
):
    if not components:
        _trace("recovery_search_empty", parent_label=parent_label)
        return None

    labels = tuple(labels for _, labels in components)
    component_count = len(components)

    _trace(
        "recovery_search_start",
        parent_label=parent_label,
        range_start=parent_range.start,
        range_end=parent_range.end,
        child_labels=labels,
    )

    accepted_prefixes = {}
    failing_index = component_count - 1
    for prefix_end in range(1, component_count):
        wildcard_ranges = ((prefix_end, component_count),)
        result = _run_recovery_probe(
            fan,
            parent_label,
            components,
            data,
            parent_range,
            wildcard_ranges,
            cache_tag,
        )
        if result is None:
            failing_index = prefix_end - 1
            break
        accepted_prefixes[prefix_end] = result
    else:
        failing_index = component_count - 1

    for anchor_index in range(failing_index + 1, component_count):
        wildcard_ranges = _synchronization_ranges(
            failing_index,
            anchor_index,
            component_count,
        )
        candidate_key = (
            parent_label,
            cache_tag,
            wildcard_ranges,
            parent_range.start,
            parent_range.end,
        )
        if candidate_key in excluded_candidates:
            _trace(
                "recovery_candidate_skipped",
                parent_label=parent_label,
                wildcard_ranges=wildcard_ranges,
                reason="previously_attempted",
            )
            continue
        result = _run_recovery_probe(
            fan,
            parent_label,
            components,
            data,
            parent_range,
            wildcard_ranges,
            cache_tag,
        )
        if result is None:
            continue
        tree, recovery_nodes = result
        return _RecoveryChoice(
            tree,
            _range_labels(components, failing_index, anchor_index),
            recovery_nodes[0],
            candidate_key,
            failing_index,
            components[anchor_index],
            parent_range,
        )

    wildcard_ranges = ((failing_index, component_count),)
    candidate_key = (
        parent_label,
        cache_tag,
        wildcard_ranges,
        parent_range.start,
        parent_range.end,
    )
    if candidate_key not in excluded_candidates:
        result = accepted_prefixes.get(failing_index)
        if result is None:
            result = _run_recovery_probe(
                fan,
                parent_label,
                components,
                data,
                parent_range,
                wildcard_ranges,
                cache_tag,
            )
        if result is not None:
            tree, recovery_nodes = result
            return _RecoveryChoice(
                tree,
                _range_labels(components, failing_index, component_count),
                recovery_nodes[0],
                candidate_key,
                failing_index,
            )

    _trace("recovery_search_failed", parent_label=parent_label)
    return None


def _repetition_placeholder(node, labels):
    """Return a component used only as the target of a recovery wildcard."""
    return (node, tuple(labels))


def _best_repetition_recovery(
    fan,
    parent_label,
    components,
    data,
    parent_range,
    excluded_candidates,
    following_component=None,
    context_range=None,
):
    """Expand an unbounded repetition and synchronize after damaged instances."""
    for repetition_index, (component_node, component_labels) in enumerate(components):
        repetition = component_node
        if (
            not isinstance(repetition, Repetition)
            and len(component_labels) == 1
            and component_labels[0] in fan.grammar
            and isinstance(fan.grammar[component_labels[0]], Repetition)
        ):
            repetition = fan.grammar[component_labels[0]]
        if not (
            isinstance(repetition, Repetition)
            and repetition.min in (0, 1)
            and repetition._max is None
        ):
            continue

        inner_labels = tuple(_labels_in_node(repetition.node))
        if len(inner_labels) != 1:
            continue

        prefix = tuple(components[:repetition_index])
        suffix = tuple(components[repetition_index + 1 :])
        probe_range = parent_range
        if not suffix and following_component is not None:
            suffix = (following_component,)
            if context_range is not None:
                probe_range = ByteRange(parent_range.start, context_range.end)

        inner = (repetition.node, inner_labels)
        suffix_labels = tuple(
            label
            for _, labels in suffix
            for label in labels
        )
        remainder = _repetition_placeholder(
            repetition.node,
            inner_labels + suffix_labels,
        )

        base_components = prefix + (remainder,)
        base_index = len(prefix)
        base_result = _run_recovery_probe(
            fan,
            parent_label,
            base_components,
            data,
            probe_range,
            ((base_index, base_index + 1),),
            ("repetition-prefix", repetition_index, 0),
        )
        if base_result is None:
            continue

        _, base_nodes = base_result
        confirmed_end = wildcard_byte_range(
            base_result[0],
            base_nodes[0],
            probe_range.start,
        ).start
        confirmed = 0
        accepted_suffix = base_result
        max_instances = probe_range.end - probe_range.start + 1

        while confirmed < max_instances:
            next_count = confirmed + 1
            candidate_components = (
                prefix
                + (inner,) * next_count
                + (remainder,)
            )
            wildcard_index = len(candidate_components) - 1
            prefix_result = _run_recovery_probe(
                fan,
                parent_label,
                candidate_components,
                data,
                probe_range,
                ((wildcard_index, wildcard_index + 1),),
                ("repetition-prefix", repetition_index, next_count),
            )
            if prefix_result is not None:
                _, prefix_nodes = prefix_result
                prefix_end = wildcard_byte_range(
                    prefix_result[0],
                    prefix_nodes[0],
                    probe_range.start,
                ).start
                if prefix_end > confirmed_end:
                    confirmed = next_count
                    confirmed_end = prefix_end
                    accepted_suffix = prefix_result
                    continue

            wildcard_component = _repetition_placeholder(
                repetition.node,
                inner_labels,
            )
            interior_components = (
                prefix
                + (inner,) * confirmed
                + (wildcard_component, inner, remainder)
            )
            damaged_index = len(prefix) + confirmed
            interior_ranges = (
                (damaged_index, damaged_index + 1),
                (damaged_index + 2, damaged_index + 3),
            )
            interior_result = _run_recovery_probe(
                fan,
                parent_label,
                interior_components,
                data,
                probe_range,
                interior_ranges,
                ("repetition-interior", repetition_index, confirmed),
            )
            if interior_result is not None:
                tree, recovery_nodes = interior_result
                damaged = wildcard_byte_range(
                    tree,
                    recovery_nodes[0],
                    probe_range.start,
                )
                candidate_key = (
                    parent_label,
                    "repetition-interior",
                    repetition_index,
                    confirmed,
                    probe_range.start,
                    probe_range.end,
                )
                if damaged.end > damaged.start:
                    if candidate_key not in excluded_candidates:
                        return _RecoveryChoice(
                            tree,
                            inner_labels,
                            recovery_nodes[0],
                            candidate_key,
                            confirmed,
                        )
                    return None

                anchor_end = wildcard_byte_range(
                    tree,
                    recovery_nodes[1],
                    probe_range.start,
                ).start
                if anchor_end > confirmed_end:
                    confirmed += 1
                    confirmed_end = anchor_end
                    accepted_suffix = interior_result
                    continue

            if suffix:
                next_component = suffix[0]
                tail_labels = tuple(
                    label
                    for _, labels in suffix[1:]
                    for label in labels
                )
                tail = _repetition_placeholder(repetition.node, tail_labels)
                boundary_components = (
                    prefix
                    + (inner,) * confirmed
                    + (wildcard_component, next_component, tail)
                )
                boundary_index = len(prefix) + confirmed
                boundary_ranges = (
                    (boundary_index, boundary_index + 1),
                    (boundary_index + 2, boundary_index + 3),
                )
                boundary_result = _run_recovery_probe(
                    fan,
                    parent_label,
                    boundary_components,
                    data,
                    probe_range,
                    boundary_ranges,
                    ("repetition-boundary", repetition_index, confirmed),
                )
                if boundary_result is not None:
                    tree, recovery_nodes = boundary_result
                    damaged = wildcard_byte_range(
                        tree,
                        recovery_nodes[0],
                        probe_range.start,
                    )
                    candidate_key = (
                        parent_label,
                        "repetition-boundary",
                        repetition_index,
                        confirmed,
                        probe_range.start,
                        probe_range.end,
                    )
                    if damaged.end > damaged.start or confirmed < repetition.min:
                        if candidate_key not in excluded_candidates:
                            return _RecoveryChoice(
                                tree,
                                inner_labels,
                                recovery_nodes[0],
                                candidate_key,
                                confirmed,
                            )
                        return None

                    expanded = prefix + (inner,) * confirmed + suffix
                    return _best_component_recovery(
                        fan,
                        parent_label,
                        expanded,
                        data,
                        probe_range,
                        excluded_candidates,
                        ("expanded-repetition", repetition_index, confirmed),
                    )
                return None

            trailing_tree, trailing_nodes = accepted_suffix
            trailing = wildcard_byte_range(
                trailing_tree,
                trailing_nodes[0],
                probe_range.start,
            )
            candidate_key = (
                parent_label,
                "repetition-trailing",
                repetition_index,
                confirmed,
                probe_range.start,
                probe_range.end,
            )
            if trailing.end > trailing.start or confirmed < repetition.min:
                if candidate_key not in excluded_candidates:
                    return _RecoveryChoice(
                        trailing_tree,
                        inner_labels,
                        trailing_nodes[0],
                        candidate_key,
                        confirmed,
                    )
            return None

    return None


def _best_recovery(
    fan: Fandango,
    parent_label: str,
    data: bytes,
    parent_range: ByteRange,
    excluded_candidates=(),
    following_component=None,
    context_range=None,
):
    components = _ordered_components(fan.grammar, parent_label)
    if not components:
        _trace("recovery_search_empty", parent_label=parent_label)
        return None

    repetition_choice = _best_repetition_recovery(
        fan,
        parent_label,
        components,
        data,
        parent_range,
        excluded_candidates,
        following_component,
        context_range,
    )
    if repetition_choice is not None:
        return repetition_choice
    return _best_component_recovery(
        fan,
        parent_label,
        components,
        data,
        parent_range,
        excluded_candidates,
    )


def _localize_structural_failure(
    fan: Fandango,
    label: str,
    data: bytes,
    byte_range: ByteRange,
    excluded_candidates=(),
    depth=0,
    following_component=None,
    context_range=None,
) -> InvalidRegion:
    _trace(
        "structural_localization",
        depth=depth,
        label=label,
        range_start=byte_range.start,
        range_end=byte_range.end,
    )
    if depth >= 50:
        return InvalidRegion((label,), byte_range)

    choice = _best_recovery(
        fan,
        label,
        data,
        byte_range,
        excluded_candidates,
        following_component,
        context_range,
    )
    rule = fan.grammar[label] if label in fan.grammar else None
    if choice is None and isinstance(rule, Alternative):
        alternatives = []
        for alternative in rule.alternatives:
            alternative_labels = _labels_in_node(alternative)
            if len(alternative_labels) != 1:
                continue
            alternative_choice = _best_recovery(
                fan,
                alternative_labels[0],
                data,
                byte_range,
                excluded_candidates,
                following_component,
                context_range,
            )
            if alternative_choice is not None:
                alternatives.append(alternative_choice)
        if alternatives:
            choice = max(
                alternatives,
                key=lambda item: (
                    item.confirmed_count,
                    -len(item.failing_labels),
                ),
            )
    if choice is None:
        return InvalidRegion((label,), byte_range)

    region = wildcard_byte_range(
        choice.tree,
        choice.recovery_node,
        byte_range.start,
    )
    if len(choice.failing_labels) != 1:
        return InvalidRegion(
            choice.failing_labels,
            region,
            choice.recovery_key,
        )

    child = choice.failing_labels[0]
    if child == label:
        return InvalidRegion((label,), region, choice.recovery_key)
    if not direct_child_labels(fan.grammar, child):
        return InvalidRegion((child,), region, choice.recovery_key)

    nested = _localize_structural_failure(
        fan,
        child,
        data,
        region,
        excluded_candidates,
        depth + 1,
        choice.following_component,
        choice.context_range,
    )
    if (
        nested.byte_range.start >= region.start
        and nested.byte_range.end <= region.end
    ):
        if nested.recovery_key is None:
            return InvalidRegion(
                nested.labels,
                nested.byte_range,
                choice.recovery_key,
            )
        return nested
    return InvalidRegion((child,), region, choice.recovery_key)


def _lowest_common_ancestor(trees):
    if not trees:
        return None

    paths = []
    for tree in trees:
        path = []
        current = tree
        while current is not None:
            path.append(current)
            current = current.parent
        paths.append(list(reversed(path)))

    common = None
    for nodes in zip(*paths):
        if all(node is nodes[0] for node in nodes):
            common = nodes[0]
        else:
            break
    return common


def _semantic_failure_region(fan: Fandango, tree):
    fan.grammar.populate_sources(tree)
    failed = [
        constraint
        for constraint in fan.constraints
        if not constraint.check(tree)
    ]
    if not failed:
        return None

    spans = _tree_spans(tree)
    referenced = []
    for label in _constraint_labels(failed[0]):
        referenced.extend(tree.find_subtrees(label))

    ancestor = _lowest_common_ancestor(referenced)
    if ancestor is None or not ancestor.symbol.is_non_terminal:
        ancestor = tree

    return InvalidRegion(
        (ancestor.symbol.name(),),
        spans[id(ancestor)],
    )


def locate_invalid_region(
    fan: Fandango,
    data: bytes,
    excluded_candidates=(),
) -> InvalidRegion:
    """Locate one minimal structural or semantic failure."""
    with _measure("structural_parse"):
        structural_tree = fan.grammar.parse(
            data,
            start=fan.start_symbol,
        )
    if structural_tree is not None:
        with _measure("semantic_analysis"):
            region = _semantic_failure_region(fan, structural_tree)
        if region is not None:
            return region

    return _localize_structural_failure(
        fan,
        fan.start_symbol,
        data,
        ByteRange(0, len(data)),
        excluded_candidates,
    )


def _reachable_labels(grammar, roots):
    pending = list(roots)
    seen = set()
    while pending:
        label = pending.pop()
        if label in seen or label not in grammar:
            continue
        seen.add(label)
        pending.extend(direct_child_labels(grammar, label))
    return seen


def create_generation_fan(
    fan: Fandango,
    region: InvalidRegion,
) -> Fandango:
    """Create a generator for only the labels covering the invalid bytes."""
    cache = _GENERATION_FAN_CACHE.setdefault(fan, {})
    cache_key = tuple(region.labels)
    cached = cache.get(cache_key)
    if cached is not None:
        _trace("generation_grammar_cache_hit", labels=cache_key)
        return cached

    _trace("generation_grammar_cache_miss", labels=cache_key)

    generation_template = _clone_compiled_fan(fan)
    grammar = generation_template.grammar
    start_label = "<__repair_start>"
    while start_label in grammar:
        start_label = f"<_{start_label[1:]}"

    nodes = [
        NonTerminalNode(
            NonTerminal(label),
            grammar.grammar_settings,
        )
        for label in region.labels
    ]
    grammar[start_label] = (
        nodes[0]
        if len(nodes) == 1
        else Concatenation(nodes, grammar.grammar_settings)
    )
    grammar.update_parser()
    grammar.prime()

    reachable = _reachable_labels(grammar, region.labels)
    local_constraints = []
    for constraint in fan.constraints:
        labels = _constraint_labels(constraint)
        if not labels or labels <= reachable:
            local_constraints.append(constraint)

    generation = Fandango._with_parsed(
        grammar,
        local_constraints,
        start_symbol=start_label,
    )
    generation._repair_specification = fan._repair_specification
    cache[cache_key] = generation
    return generation


def generate_replacement(
    generation_fan: Fandango,
    label: str,
) -> bytes:
    """Generate fresh bytes; label is retained for diagnostic errors."""
    solutions = generation_fan.fuzz(
        desired_solutions=1,
        max_generations=200,
        population_size=50,
    )
    if not solutions:
        raise RuntimeError(f"Fandango could not generate a replacement for {label}")
    return bytes(solutions[0])


def replace_byte_range(
    data: bytes,
    byte_range: ByteRange,
    replacement: bytes,
) -> bytes:
    if not 0 <= byte_range.start <= byte_range.end <= len(data):
        raise ValueError(f"invalid byte range: {byte_range}")
    return data[: byte_range.start] + replacement + data[byte_range.end :]


def repair_data(fan: Fandango, data: bytes) -> bytes:
    """Repair one region at a time and reparse after every replacement."""
    attempted_candidates = set()
    iteration = 0

    while True:
        iteration += 1
        _trace(
            "repair_iteration_start",
            iteration=iteration,
            data_bytes=len(data),
            attempted_candidates=len(attempted_candidates),
        )
        if parse_complete(fan, data) is not None:
            _trace(
                "repair_complete",
                iteration=iteration,
                data_bytes=len(data),
            )
            return data

        region = locate_invalid_region(
            fan,
            data,
            attempted_candidates,
        )
        _trace(
            "invalid_region_located",
            iteration=iteration,
            labels=region.labels,
            range_start=region.byte_range.start,
            range_end=region.byte_range.end,
            region_bytes=region.byte_range.end - region.byte_range.start,
            recovery_key=region.recovery_key,
        )
        with _measure("generation_grammar_setup"):
            generation = create_generation_fan(fan, region)
        with _measure("replacement_generation"):
            replacement = generate_replacement(
                generation,
                " ".join(region.labels),
            )
        _trace(
            "replacement_generated",
            iteration=iteration,
            labels=region.labels,
            replaced_bytes=region.byte_range.end - region.byte_range.start,
            replacement_bytes=len(replacement),
        )
        with _measure("byte_replacement"):
            candidate = replace_byte_range(data, region.byte_range, replacement)
        if candidate == data:
            if region.recovery_key is not None:
                attempted_candidates.add(region.recovery_key)
                _trace(
                    "replacement_no_progress",
                    iteration=iteration,
                    action="exclude_candidate",
                    recovery_key=region.recovery_key,
                )
                continue
            _trace(
                "replacement_no_progress",
                iteration=iteration,
                action="fail",
            )
            raise RuntimeError(
                f"replacement for {' '.join(region.labels)} made no progress"
            )

        if region.recovery_key is not None:
            attempted_candidates.add(region.recovery_key)
        data = candidate
        _trace(
            "replacement_applied",
            iteration=iteration,
            data_bytes=len(data),
            attempted_candidates=len(attempted_candidates),
        )


def main() -> None:
    global _TIMING_STARTED

    parser = argparse.ArgumentParser(
        description="Repair a binary using a Fandango specification."
    )
    parser.add_argument("binary", type=Path)
    parser.add_argument("fan", type=Path)
    parser.add_argument(
        "--timeout",
        type=float,
        help="stop after this many seconds and print timing results",
    )
    args = parser.parse_args()
    if args.timeout is not None and args.timeout <= 0:
        parser.error("--timeout must be greater than zero")

    with _TIMING_LOCK:
        _TIMINGS.clear()
        _TIMING_COUNTS.clear()
        _ACTIVE_TIMINGS.clear()
    _TIMING_STARTED = time.perf_counter()
    _open_trace(args.binary, args.fan, args.timeout)
    timeout_stop = _start_timeout(args.timeout) if args.timeout else None
    status = "failed"

    try:
        with _measure("file_read"):
            specification = args.fan.read_text(encoding="utf-8")
            data = args.binary.read_bytes()
        with _measure("initial_grammar_compile"):
            fan = compile_fan(specification)

        if parse_complete(fan, data) is not None:
            _trace("input_already_valid", data_bytes=len(data))
            status = "finished"
            return

        repaired = repair_data(fan, data)
        output = args.binary.with_suffix(".repair")
        with _measure("file_write"):
            output.write_bytes(repaired)
        _trace(
            "repair_output_written",
            output=str(output.resolve()),
            data_bytes=len(repaired),
        )
        print(output)
        status = "finished"
    except BaseException as error:
        _trace(
            "program_error",
            error_type=type(error).__name__,
            message=str(error),
        )
        raise
    finally:
        if timeout_stop is not None:
            timeout_stop.set()
        _print_timings(status)
        _trace("program_end", status=status)
        _close_trace()


if __name__ == "__main__":
    main()
