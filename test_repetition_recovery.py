import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import repair
import generate_test
import run_test


PLUS_SPEC = """\
<start> ::= <chunks> <end>
<chunks> ::= <chunk>+
<chunk> ::= b'AB'
<end> ::= b'Z'
"""

STAR_SPEC = PLUS_SPEC.replace("<chunk>+", "<chunk>*")


class RepetitionRecoveryTests(unittest.TestCase):
    def assert_repair(self, specification, damaged, expected):
        fan = repair.compile_fan(specification)
        repaired = repair.repair_data(fan, damaged)
        self.assertEqual(repaired, expected)
        self.assertIsNotNone(repair.parse_complete(fan, repaired))

    def test_middle_corruption_uses_later_chunk_anchor(self):
        self.assert_repair(PLUS_SPEC, b"ABxxABZ", b"ABABABZ")

    def test_consecutive_corrupt_chunks_become_one_chunk(self):
        self.assert_repair(PLUS_SPEC, b"ABxxxxABZ", b"ABABABZ")

    def test_trailing_corruption_uses_following_label_anchor(self):
        self.assert_repair(PLUS_SPEC, b"ABxxZ", b"ABABZ")

    def test_corrupted_following_label_is_not_a_chunk(self):
        self.assert_repair(PLUS_SPEC, b"ABX", b"ABZ")

    def test_plus_inserts_required_chunk_and_star_allows_zero(self):
        self.assert_repair(PLUS_SPEC, b"Z", b"ABZ")
        fan = repair.compile_fan(STAR_SPEC)
        self.assertIsNotNone(repair.parse_complete(fan, b"Z"))

    def test_star_repairs_a_nonempty_damaged_region(self):
        self.assert_repair(STAR_SPEC, b"xxZ", b"ABZ")

    def test_recovery_probe_defers_constraints_until_complete_parse(self):
        fan = repair.compile_fan("""\
<start> ::= <A> <B>
<A> ::= b'A'
<B> ::= b'B'
where bytes(<A>) == b'X'
""")
        components = repair._ordered_components(fan.grammar, "<start>")
        probe = repair._run_recovery_probe(
            fan,
            "<start>",
            components,
            b"AZ",
            repair.ByteRange(0, 2),
            ((1, 2),),
        )
        self.assertIsNotNone(probe)
        self.assertIsNone(repair.parse_complete(fan, b"AB"))

    def test_full_and_mini_cases_share_the_same_log_path(self):
        root = Path(repair.__file__).resolve().parent
        expected = root / "logs" / "png-container" / "case_0001.log"
        for suite in ("test_cases", "mini-test-cases"):
            binary = root / suite / "png-container" / "case_0001" / "corrupted.bin"
            self.assertEqual(repair._trace_path(binary), expected)

    def test_reset_logs_removes_old_logs(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            logs = Path(temporary_directory) / "logs"
            logs.mkdir()
            (logs / "old.log").write_text("old", encoding="utf-8")
            run_test.reset_logs(logs)
            self.assertEqual(list(logs.iterdir()), [])

    def test_generation_enforces_minimum_size_and_writes_both_files(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "validator").mkdir()
            fan_name = "validator/example.fan"
            (root / fan_name).write_text(
                "<start> ::= b'AAAAAAAAAA'\n",
                encoding="utf-8",
            )
            config = {
                "seed": 0,
                "fuzz_max_generations": 50,
                "fuzz_population_size": 10,
                "file_size_ranges": {
                    "example.fan": {"minimum": 10, "maximum": 10}
                },
                "default_corruption_bytes": 1,
                "max_corruption_attempts": 2,
                "corruption_types": ["replacement"],
            }
            generate_test.generate_single_case(fan_name, 1, config, root)
            case = root / "test_cases" / "example" / "case_0001"
            self.assertGreaterEqual((case / "clean.bin").stat().st_size, 10)
            self.assertTrue((case / "corrupted.bin").is_file())

    def test_reset_test_suites_removes_both_old_suites(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            for name in ("test_cases", "mini-test-cases"):
                path = root / name
                path.mkdir()
                (path / "old").write_text("old", encoding="utf-8")
            generate_test.reset_test_suites(root)
            self.assertEqual(list((root / "test_cases").iterdir()), [])
            self.assertFalse((root / "mini-test-cases").exists())

    def test_every_validator_has_a_valid_size_configuration(self):
        root = Path(generate_test.__file__).resolve().parent
        config = json.loads(
            (root / "corrupt-config.json").read_text(encoding="utf-8")
        )
        config["fan_files"] = generate_test.discover_fan_files(root)
        generate_test.validate_config(config, root)

    def test_runner_uses_every_available_worker_up_to_case_count(self):
        with mock.patch.object(run_test.os, "process_cpu_count", return_value=8):
            self.assertEqual(run_test.test_worker_count(20), 8)
            self.assertEqual(run_test.test_worker_count(3), 3)

    def test_results_are_aggregated_and_grouped_by_file_type(self):
        cases = [
            {
                "id": "png/case_0001",
                "file_type": "png",
                "status": "pass",
                "case_time_seconds": 2.0,
                "corruption_operations": 10,
                "byte_diff": 3,
                "error": None,
            },
            {
                "id": "png/case_0002",
                "file_type": "png",
                "status": "fail",
                "case_time_seconds": 4.0,
                "corruption_operations": 10,
                "byte_diff": None,
                "error": "timeout",
            },
        ]
        results = run_test.build_results("mini", 600, 2, 4.5, cases)
        self.assertEqual(results["summary"]["successful_cases"], 1)
        self.assertEqual(results["summary"]["total_byte_diff"], 3)
        self.assertEqual(results["file_types"]["png"]["summary"]["failed_cases"], 1)
        self.assertEqual(len(results["file_types"]["png"]["cases"]), 2)


if __name__ == "__main__":
    unittest.main()
