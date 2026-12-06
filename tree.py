import argparse
from pathlib import Path
from typing import Any


def build_grammar_tree(fan_path: Path) -> Any:
    """Build a hierarchy of labels, alternatives, and repetitions from a .fan file."""
    pass


def load_binary(binary_path: Path) -> bytes:
    """Load the binary input that will be checked against the grammar tree."""
    pass


def parse_strict(grammar_tree: Any, data: bytes) -> Any | None:
    """Return a complete parse tree, or None when the original grammar rejects data."""
    pass


def find_first_failing_label(
    grammar_tree: Any,
    data: bytes,
    *,
    start: int,
    end: int,
) -> Any:
    """Find the first child label that cannot strictly parse its assigned byte region."""
    pass


def find_next_synchronization_label(failing_label: Any) -> Any | None:
    """Find the next sibling that can anchor the end of a damaged region."""
    pass


def partition_constraints_for_recovery(
    grammar_tree: Any,
    failing_label: Any,
) -> tuple[list[Any], list[Any]]:
    """Separate constraints to retain from constraints local to the wildcarded label."""
    pass


def build_recovery_grammar(
    grammar_tree: Any,
    failing_label: Any,
    synchronization_label: Any,
) -> Any:
    """Temporarily replace the failing label with <byte>* in an in-memory grammar."""
    pass


def enumerate_recovery_trees(
    recovery_grammar: Any,
    data: bytes,
    *,
    start: int,
    end: int,
) -> list[Any]:
    """Return every partial or complete recovery parse available for the byte region."""
    pass


def score_recovery_tree(recovery_tree: Any) -> tuple[int, int, int]:
    """Score total bytes consumed, original-label bytes matched, and wildcard size."""
    pass


def select_best_recovery_tree(recovery_trees: list[Any]) -> Any | None:
    """Select the tree accepting the most bytes and then the smallest wildcard region."""
    pass


def invalid_region_from_recovery(
    recovery_tree: Any,
    failing_label: Any,
) -> tuple[int, int]:
    """Return the absolute start and end offsets consumed by the temporary wildcard."""
    pass


def localize_minimal_invalid_region(
    grammar_tree: Any,
    label: Any,
    data: bytes,
    *,
    start: int,
    end: int,
) -> Any | None:
    """Recursively descend until no smaller invalid label and byte region can be proven."""
    pass


def generate_replacement(
    fan_path: Path,
    invalid_region: Any,
    data: bytes,
) -> bytes:
    """Ask Fandango to generate fresh bytes for the original failing label."""
    pass


def splice_replacement(
    data: bytes,
    invalid_region: Any,
    replacement: bytes,
) -> bytes:
    """Replace the invalid byte interval while preserving the surrounding bytes."""
    pass


def repair_first_invalid_region(
    fan_path: Path,
    grammar_tree: Any,
    data: bytes,
) -> bytes:
    """Locate, regenerate, and replace one minimal invalid region."""
    pass


def repair_until_valid(fan_path: Path, binary_path: Path) -> bytes:
    """Repair one region at a time, rebuilding offsets and reparsing after each change."""
    pass


def main() -> None:
    """Parse the input binary and write a valid .repair file only when needed."""
    parser = argparse.ArgumentParser(
        description="Parse a binary file and repair it using a Fandango specification."
    )
    parser.add_argument("binary", type=Path, help="binary file to parse")
    parser.add_argument("fan", type=Path, help="Fandango .fan specification")
    args = parser.parse_args()

    grammar_tree = build_grammar_tree(args.fan)
    data = load_binary(args.binary)
    if parse_strict(grammar_tree, data) is not None:
        return

    repaired_data = repair_until_valid(args.fan, args.binary)
    args.binary.with_suffix(".repair").write_bytes(repaired_data)


if __name__ == "__main__":
    main()
