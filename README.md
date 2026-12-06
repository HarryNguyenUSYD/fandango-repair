# Fandango Research

An experimental grammar-based binary repair tool built on [Fandango](https://fandango-fuzzer.github.io/).

## Core features

- **Grammar-guided repair:** Uses `.fan` specifications to locate invalid byte regions and generate valid replacements.
- **Minimal edits:** Preserves valid surrounding data and replaces the smallest recoverable region.
- **Iterative recovery:** Repairs one structural or semantic failure at a time until the input parses successfully.
- **Format coverage:** Includes Fandango validators for 30+ archive, image, audio, compression, and data formats.
- **Reproducible fixtures:** Generates seeded clean/corrupted file pairs using byte replacement, insertion, and removal.
- **Parallel evaluation:** Runs repair cases concurrently, validates outputs with Fandango, and records byte-level differences.
- **Diagnostics:** Emits per-repair timing information and trace logs, with an optional timeout.

## Requirements

- Python 3.10+
- Fandango installed as both a Python package and the `fandango` command

## Commands

Run these commands from the repository root.

Repair a file (writes `<input>.repair`; already-valid files produce no output file):

```sh
python repair.py path/to/corrupted.bin validator/png-png-container.fan
```

Set a repair timeout in seconds:

```sh
python repair.py path/to/corrupted.bin validator/png-png-container.fan --timeout 60
```

Generate the full and mini fixture suites from `corrupt-config.json`:

```sh
python generate_test.py
```

Run the mini suite (PNG, TIFF, and WAV):

```sh
python run_test.py
```

Run the full suite:

```sh
python run_test.py --full
```

Run the focused repetition-recovery unit tests:

```sh
python -m unittest test_repetition_recovery.py
```

Suite runs write detailed case logs under `logs/` and a summary to `test-results.json`.
