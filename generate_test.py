import argparse
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from fandango import Fandango


ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "corrupt-config.json"
MINI_FANS = {
    "validator/png-png-container.fan",
    "validator/tiff-tiff.fan",
    "validator/wav-wav.fan",
}


def derived_seed(*parts) -> int:
    value = ":".join(map(str, parts)).encode()
    return int.from_bytes(hashlib.sha256(value).digest()[:8], "big")


def corruption_operations(count, kinds, randomizer):
    operations = kinds * (count // len(kinds))
    operations += randomizer.sample(kinds, count % len(kinds))
    randomizer.shuffle(operations)
    return operations


def corrupt(data: bytes, operations: list[str], randomizer: random.Random) -> bytes:
    corrupted = bytearray(data)
    for operation in operations:
        if operation == "replacement":
            if not corrupted:
                raise ValueError("cannot replace a byte in an empty input")
            position = randomizer.randrange(len(corrupted))
            original = corrupted[position]
            replacement = randomizer.randrange(255)
            corrupted[position] = replacement if replacement < original else replacement + 1
        elif operation == "insertion":
            position = randomizer.randrange(len(corrupted) + 1)
            corrupted.insert(position, randomizer.randrange(256))
        elif operation == "removal":
            if not corrupted:
                raise ValueError("cannot remove a byte in an empty input")
            del corrupted[randomizer.randrange(len(corrupted))]
        else:
            raise ValueError(f"unknown corruption type: {operation}")
    return bytes(corrupted)


def parses(fan, data):
    return next(fan.parse(data), None) is not None


def invalid_corruption(
    clean,
    fan,
    count,
    kinds,
    base_seed,
    max_attempts,
    minimum_size,
    maximum_size,
):
    for attempt in range(max_attempts):
        seed = derived_seed(base_seed, attempt)
        randomizer = random.Random(seed)
        operations = corruption_operations(count, kinds, randomizer)
        try:
            corrupted = corrupt(clean, operations, randomizer)
        except ValueError:
            continue
        if not minimum_size <= len(corrupted) <= maximum_size:
            continue
        if not parses(fan, corrupted):
            return corrupted, operations, seed, attempt + 1
    raise RuntimeError(
        f"could not produce an invalid file after {max_attempts} attempts"
    )


def validate_config(config, root):
    if config["test_cases_per_fan"] < 1:
        raise ValueError("test_cases_per_fan must be positive")
    if config["default_corruption_bytes"] < 1:
        raise ValueError("default_corruption_bytes must be positive")
    if config["generation_case_timeout_seconds"] <= 0:
        raise ValueError("generation_case_timeout_seconds must be positive")
    if config["max_generation_workers"] < 1:
        raise ValueError("max_generation_workers must be positive")
    if config["fuzz_max_generations"] < 1:
        raise ValueError("fuzz_max_generations must be positive")
    if config["fuzz_population_size"] < 1:
        raise ValueError("fuzz_population_size must be positive")
    if config["max_corruption_attempts"] < 1:
        raise ValueError("max_corruption_attempts must be positive")
    if not config["corruption_types"]:
        raise ValueError("at least one corruption type is required")
    if not config["fan_files"]:
        raise ValueError("at least one .fan file is required")
    paths = [root / path for path in config["fan_files"]]
    missing = [str(path) for path in paths if not path.is_file()]
    if missing:
        raise FileNotFoundError(", ".join(missing))
    stems = [path.stem for path in paths]
    if len(stems) != len(set(stems)):
        raise ValueError("configured .fan files must have unique stems")
    expected = {path.name for path in paths}
    configured = set(config["file_size_ranges"])
    if expected != configured:
        missing_ranges = sorted(expected - configured)
        extra_ranges = sorted(configured - expected)
        raise ValueError(
            f"file_size_ranges mismatch: missing={missing_ranges}, extra={extra_ranges}"
        )
    for fan_name, size_range in config["file_size_ranges"].items():
        minimum = size_range["minimum"]
        maximum = size_range["maximum"]
        if maximum < 1:
            raise ValueError(f"invalid maximum for {fan_name}: {maximum}")
        if minimum is not None and (minimum < 1 or minimum > maximum):
            raise ValueError(f"invalid minimum for {fan_name}: {minimum}")


def discover_fan_files(root):
    return [
        path.relative_to(root).as_posix()
        for path in sorted((root / "validator").glob("*.fan"))
    ]


def generate_single_case(fan_name, case_index, config, root):
    started = time.perf_counter()
    fan_path = root / fan_name
    size_range = config["file_size_ranges"][fan_path.name]
    minimum = size_range["minimum"]
    maximum = size_range["maximum"]
    if minimum is None:
        raise RuntimeError(f"{fan_path.name} has no feasible configured size range")
    fan = Fandango(fan_path.read_text(encoding="utf-8"), use_cache=False)
    generation_seed = config["seed"] + case_index
    generated = fan.fuzz(
        extra_constraints=[
            f"len(bytes(<start>)) >= {minimum}",
            f"len(bytes(<start>)) <= {maximum}",
        ],
        desired_solutions=1,
        max_generations=config["fuzz_max_generations"],
        population_size=config["fuzz_population_size"],
        random_seed=generation_seed,
    )
    if len(generated) != 1:
        raise RuntimeError(f"generated {len(generated)} cases instead of 1")
    clean = bytes(generated[0])
    if not minimum <= len(clean) <= maximum:
        raise RuntimeError(
            f"generated {len(clean)} bytes outside {minimum}..{maximum}"
        )
    case_seed = derived_seed(config["seed"], fan_name, case_index, "corruption")
    corrupted, operations, corruption_seed, attempts = invalid_corruption(
        clean,
        fan,
        config["default_corruption_bytes"],
        config["corruption_types"],
        case_seed,
        config["max_corruption_attempts"],
        minimum,
        maximum,
    )

    relative_dir = Path("test_cases") / fan_path.stem / f"case_{case_index:04d}"
    case_dir = root / relative_dir
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / "clean.bin").write_bytes(clean)
    (case_dir / "corrupted.bin").write_bytes(corrupted)
    metadata = {
        "fan_file": Path(fan_name).as_posix(),
        "case_index": case_index,
        "generation_seed": generation_seed,
        "corruption_seed": corruption_seed,
        "corruption_attempts": attempts,
        "corruption_operations": operations,
        "corruption_count": len(operations),
        "clean_bytes": len(clean),
        "corrupted_bytes": len(corrupted),
        "minimum_clean_bytes": minimum,
        "maximum_clean_bytes": maximum,
    }
    (case_dir / "metadata.json").write_text(
        json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
    )
    return {
        "id": f"{fan_path.stem}/case_{case_index:04d}",
        "directory": relative_dir.as_posix(),
        "fan_file": Path(fan_name).as_posix(),
        "corruption_attempts": attempts,
        "generation_seconds": time.perf_counter() - started,
    }


def run_case_subprocess(fan_name, case_index, config, root):
    command = [
        sys.executable,
        str(root / "generate_test.py"),
        "--generate-case",
        fan_name,
        str(case_index),
    ]
    timeout = config["generation_case_timeout_seconds"]
    try:
        process = subprocess.run(
            command,
            cwd=root,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"case {case_index} exceeded {timeout} seconds")
    if process.returncode != 0:
        output = (process.stderr or process.stdout).strip().splitlines()
        raise RuntimeError(output[-1] if output else f"exit code {process.returncode}")
    return json.loads(process.stdout)


def remove_failed_fan(result, root):
    fan_path = root / result["fan_file"]
    case_root = root / "test_cases" / fan_path.stem
    if case_root.exists():
        shutil.rmtree(case_root)
    if fan_path.exists():
        fan_path.unlink()


def write_manifest(path, cases):
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "cases": cases}, indent=2) + "\n",
        encoding="utf-8",
    )


def reset_test_suites(root):
    for name in ("test_cases", "mini-test-cases"):
        path = root / name
        if path.exists():
            shutil.rmtree(path)
    (root / "test_cases").mkdir()


def build_mini_suite(cases, root):
    mini_root = root / "mini-test-cases"
    if mini_root.exists():
        shutil.rmtree(mini_root)
    mini_cases = []
    for case in cases:
        if case["fan_file"] not in MINI_FANS:
            continue
        source = root / case["directory"]
        relative = Path("mini-test-cases") / Path(case["directory"]).relative_to(
            "test_cases"
        )
        shutil.copytree(source, root / relative)
        mini_cases.append({**case, "directory": relative.as_posix()})
    write_manifest(mini_root / "manifest.json", mini_cases)
    return mini_cases


def generate_cases(config, root=ROOT):
    config = {**config, "fan_files": discover_fan_files(root)}
    validate_config(config, root)
    reset_test_suites(root)
    output_root = root / "test_cases"
    started = time.perf_counter()
    eligible_fans = [
        fan_name
        for fan_name in config["fan_files"]
        if config["file_size_ranges"][Path(fan_name).name]["minimum"] is not None
    ]
    for fan_name in set(config["fan_files"]) - set(eligible_fans):
        print(
            f"SKIPPED {fan_name}: no valid file can fit the configured maximum",
            flush=True,
        )
    job_count = len(eligible_fans) * config["test_cases_per_fan"]
    worker_count = min(
        job_count, os.cpu_count() or 1, config["max_generation_workers"]
    )
    cases_by_fan = {fan_name: [] for fan_name in eligible_fans}
    errors_by_fan = {fan_name: [] for fan_name in eligible_fans}
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = {
            executor.submit(
                run_case_subprocess,
                fan_name,
                case_index,
                config,
                root,
            ): (fan_name, case_index)
            for case_index in range(1, config["test_cases_per_fan"] + 1)
            for fan_name in eligible_fans
        }
        for future in as_completed(futures):
            fan_name, case_index = futures[future]
            try:
                cases_by_fan[fan_name].append(future.result())
                print(
                    f"GENERATED {fan_name} case {case_index}/"
                    f"{config['test_cases_per_fan']}",
                    flush=True,
                )
            except Exception as error:
                errors_by_fan[fan_name].append(error)
                print(
                    f"FAILED {fan_name} case {case_index}: "
                    f"{type(error).__name__}: {error}",
                    flush=True,
                )

    cases = []
    for fan_name in eligible_fans:
        fan_cases = sorted(cases_by_fan[fan_name], key=lambda case: case["id"])
        if errors_by_fan[fan_name] or len(fan_cases) != config["test_cases_per_fan"]:
            remove_failed_fan({"fan_file": fan_name}, root)
            reason = errors_by_fan[fan_name][0] if errors_by_fan[fan_name] else "missing cases"
            print(f"REMOVED {fan_name}: {reason}", flush=True)
            continue
        cases.extend(fan_cases)
        print(f"KEPT {fan_name}: {len(fan_cases)} cases", flush=True)

    write_manifest(output_root / "manifest.json", cases)
    mini_cases = build_mini_suite(cases, root)
    print(
        f"Generated {len(cases)} full cases and {len(mini_cases)} mini cases "
        f"in {time.perf_counter() - started:.2f}s",
        flush=True,
    )
    return {"version": 1, "cases": cases}


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--generate-case", nargs=2, metavar=("FAN", "INDEX"))
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if args.generate_case:
        fan_name, case_index = args.generate_case
        print(json.dumps(generate_single_case(fan_name, int(case_index), config, ROOT)))
        return
    generate_cases(config)


if __name__ == "__main__":
    main()
