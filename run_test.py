import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "corrupt-config.json"
MINI_MANIFEST_PATH = ROOT / "mini-test-cases" / "manifest.json"
FULL_MANIFEST_PATH = ROOT / "test_cases" / "manifest.json"
LOGS_PATH = ROOT / "logs"
RESULTS_PATH = ROOT / "test-results.json"


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--full",
        action="store_true",
        help="run the full test suite instead of PNG, TIFF, and WAV only",
    )
    return parser.parse_args()


def byte_levenshtein(left: bytes, right: bytes) -> int:
    prefix = 0
    limit = min(len(left), len(right))
    while prefix < limit and left[prefix] == right[prefix]:
        prefix += 1
    left = left[prefix:]
    right = right[prefix:]

    suffix = 0
    limit = min(len(left), len(right))
    while suffix < limit and left[-suffix - 1] == right[-suffix - 1]:
        suffix += 1
    if suffix:
        left = left[:-suffix]
        right = right[:-suffix]

    if len(left) < len(right):
        left, right = right, left
    if not right:
        return len(left)

    previous = list(range(len(right) + 1))
    for row, left_byte in enumerate(left, start=1):
        current = [row]
        for column, right_byte in enumerate(right, start=1):
            current.append(
                min(
                    current[-1] + 1,
                    previous[column] + 1,
                    previous[column - 1] + (left_byte != right_byte),
                )
            )
        previous = current
    return previous[-1]


def run_process(command, timeout):
    started = time.perf_counter()
    try:
        process = subprocess.run(
            command,
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return process, time.perf_counter() - started, None
    except subprocess.TimeoutExpired:
        return None, time.perf_counter() - started, "timeout"


def process_error(process):
    output = (process.stderr or process.stdout).strip().splitlines()
    return output[-1] if output else f"exit code {process.returncode}"


def reset_logs(path=LOGS_PATH):
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)


def test_worker_count(total_cases):
    available = getattr(os, "process_cpu_count", os.cpu_count)() or 1
    return min(total_cases, available)


def build_results(suite, timeout, worker_count, runtime, case_results):
    grouped = {}
    for result in sorted(case_results, key=lambda item: item["id"]):
        file_type = result["file_type"]
        group = grouped.setdefault(file_type, {"cases": []})
        group["cases"].append({
            key: value for key, value in result.items() if key != "file_type"
        })

    for group in grouped.values():
        cases = group["cases"]
        passed = sum(case["status"] == "pass" for case in cases)
        group["summary"] = {
            "total_cases": len(cases),
            "successful_cases": passed,
            "failed_cases": len(cases) - passed,
            "total_case_time_seconds": round(
                sum(case["case_time_seconds"] for case in cases), 6
            ),
            "total_corruption_operations": sum(
                case["corruption_operations"] for case in cases
            ),
            "total_byte_diff": sum(
                case["byte_diff"] or 0 for case in cases
            ),
        }

    passed = sum(result["status"] == "pass" for result in case_results)
    return {
        "suite": suite,
        "case_timeout_seconds": timeout,
        "worker_count": worker_count,
        "summary": {
            "wall_clock_runtime_seconds": round(runtime, 6),
            "total_cases": len(case_results),
            "successful_cases": passed,
            "failed_cases": len(case_results) - passed,
            "total_case_time_seconds": round(
                sum(result["case_time_seconds"] for result in case_results), 6
            ),
            "total_corruption_operations": sum(
                result["corruption_operations"] for result in case_results
            ),
            "total_byte_diff": sum(
                result["byte_diff"] or 0 for result in case_results
            ),
        },
        "file_types": dict(sorted(grouped.items())),
    }


def run_case(case, timeout, fandango):
    case_dir = (ROOT / case["directory"]).resolve()
    if not case_dir.is_relative_to(ROOT.resolve()):
        raise ValueError(f"case path escapes repository: {case['directory']}")

    clean_path = case_dir / "clean.bin"
    corrupted_path = case_dir / "corrupted.bin"
    repaired_path = corrupted_path.with_suffix(".repair")
    fan_path = ROOT / case["fan_file"]
    metadata = json.loads((case_dir / "metadata.json").read_text(encoding="utf-8"))

    if repaired_path.exists():
        repaired_path.unlink()

    repair_command = [
        sys.executable,
        str(ROOT / "repair.py"),
        str(corrupted_path),
        str(fan_path),
        "--timeout",
        str(timeout),
    ]
    print(
        f"  [{case['id']}] Phase: repair "
        f"(timeout={timeout + 5:.0f}s)",
        flush=True,
    )
    repair_process, repair_time, error = run_process(repair_command, timeout + 5)
    if error:
        return False, repair_time, metadata["corruption_count"], None, error
    if repair_process.returncode != 0:
        return (
            False,
            repair_time,
            metadata["corruption_count"],
            None,
            process_error(repair_process),
        )
    if not repaired_path.is_file():
        return False, repair_time, metadata["corruption_count"], None, "no repair file"
    print(
        f"  [{case['id']}] Repair complete in {repair_time:.2f}s; "
        "phase: validation "
        f"(timeout={timeout:.0f}s)",
        flush=True,
    )

    validation_command = [
        fandango,
        "parse",
        "-f",
        str(fan_path),
        "--file-mode",
        "binary",
        "--format",
        "none",
        str(repaired_path),
    ]
    validation_process, validation_time, error = run_process(validation_command, timeout)
    total_time = repair_time + validation_time
    if error:
        return False, total_time, metadata["corruption_count"], None, "validation timeout"
    if validation_process.returncode != 0:
        return (
            False,
            total_time,
            metadata["corruption_count"],
            None,
            "repaired file is not parsable",
        )

    clean = clean_path.read_bytes()
    repaired = repaired_path.read_bytes()
    print(
        f"  [{case['id']}] Validation complete in {validation_time:.2f}s; "
        f"phase: byte diff (clean={len(clean)} bytes, repaired={len(repaired)} bytes)",
        flush=True,
    )
    diff_started = time.perf_counter()
    byte_diff = byte_levenshtein(clean, repaired)
    print(
        f"  [{case['id']}] Byte diff complete in "
        f"{time.perf_counter() - diff_started:.2f}s",
        flush=True,
    )
    return True, total_time, metadata["corruption_count"], byte_diff, None


def main() -> int:
    args = parse_args()
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    manifest_path = FULL_MANIFEST_PATH if args.full else MINI_MANIFEST_PATH
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    timeout = config["case_timeout_seconds"]
    fandango = shutil.which("fandango")
    if fandango is None:
        raise RuntimeError("fandango executable not found")

    reset_logs()

    started = time.perf_counter()
    successes = 0
    total_corruptions = 0
    total_byte_diff = 0
    total_cases = len(manifest["cases"])
    worker_count = 0
    case_results = []

    if total_cases:
        worker_count = test_worker_count(total_cases)
        print(f"Running {total_cases} cases with {worker_count} workers", flush=True)
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = {
                executor.submit(run_case, case, timeout, fandango): case
                for case in manifest["cases"]
            }
            for completed, future in enumerate(as_completed(futures), start=1):
                case = futures[future]
                success, duration, corruptions, byte_diff, error = future.result()
                case_results.append({
                    "id": case["id"],
                    "file_type": Path(case["fan_file"]).stem,
                    "status": "pass" if success else "fail",
                    "case_time_seconds": round(duration, 6),
                    "corruption_operations": corruptions,
                    "byte_diff": byte_diff,
                    "error": error,
                })
                total_corruptions += corruptions
                elapsed = time.perf_counter() - started
                if success:
                    successes += 1
                    total_byte_diff += byte_diff
                    print(
                        f"[{completed}/{total_cases} | {elapsed:.2f}s] "
                        f"PASS {case['id']}: case_time={duration:.2f}s, "
                        f"corruptions={corruptions}, byte_diff={byte_diff}"
                    )
                else:
                    print(
                        f"[{completed}/{total_cases} | {elapsed:.2f}s] "
                        f"FAIL {case['id']}: case_time={duration:.2f}s, "
                        f"corruptions={corruptions}, error={error}"
                    )

    total_runtime = time.perf_counter() - started
    print()
    print(f"Total runtime: {total_runtime:.2f}s")
    print(f"Total cases: {total_cases}")
    print(f"Total corruption operations: {total_corruptions}")
    print(f"Successful cases: {successes}/{total_cases}")
    print(f"Total byte diff: {total_byte_diff}")
    results = build_results(
        "full" if args.full else "mini",
        timeout,
        worker_count,
        total_runtime,
        case_results,
    )
    RESULTS_PATH.write_text(
        json.dumps(results, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Results written to: {RESULTS_PATH}")
    return 0 if successes == total_cases else 1


if __name__ == "__main__":
    raise SystemExit(main())
