import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness import (
    ARMS,
    ARM_BY_NAME,
    DEFAULT_INSTRUCTION,
    BenchmarkConfig,
    BenchmarkError,
    Task,
    _check_worktree_contamination,
    _run_codex,
    _run_trial,
    _task_environment,
    _validate_codex_home,
    build_codex_command,
    build_schedule,
    collect_event_metrics,
    load_manifest,
    run_experiment,
    summarize_results,
)


class ManifestTests(unittest.TestCase):
    def test_loads_paths_relative_to_the_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            repository = root / "repository"
            repository.mkdir()
            (root / "deixis").touch()
            (root / "deixis.toml").touch()
            manifest = root / "benchmark.toml"
            manifest.write_text(
                """
schema_version = 1
model = "test-model"
reasoning_effort = "medium"
repetitions = 2
seed = 17
agent_timeout_seconds = 900
evaluation_timeout_seconds = 300
deixis_command = "deixis"
deixis_config = "deixis.toml"

[[tasks]]
id = "example"
repository = "repository"
revision = "HEAD"
prompt = "Fix the bug."
evaluation_command = ["cargo", "test"]
tags = ["rust", "semantic"]
""".strip()
                + "\n",
                encoding="utf-8",
            )

            config = load_manifest(manifest)

            self.assertEqual(config.model, "test-model")
            self.assertEqual(config.repetitions, 2)
            self.assertEqual(config.deixis_command, (root / "deixis").resolve())
            self.assertEqual(config.deixis_config, (root / "deixis.toml").resolve())
            self.assertEqual(config.tasks[0].repository, repository.resolve())
            self.assertEqual(config.tasks[0].tags, ("rust", "semantic"))
            self.assertEqual(config.instruction, DEFAULT_INSTRUCTION)


class ScheduleTests(unittest.TestCase):
    def test_schedule_is_balanced_and_reproducible(self) -> None:
        tasks = (
            Task("one", Path("/repo/one"), "HEAD", "One", ("test",)),
            Task("two", Path("/repo/two"), "HEAD", "Two", ("test",)),
        )

        first = build_schedule(tasks, tuple(ARMS), repetitions=3, seed=42)
        second = build_schedule(tasks, tuple(ARMS), repetitions=3, seed=42)

        self.assertEqual(first, second)
        self.assertEqual(len(first), 2 * 3 * len(ARMS))
        for task in tasks:
            for repetition in range(1, 4):
                observed = {
                    trial.arm.name
                    for trial in first
                    if trial.task.id == task.id and trial.repetition == repetition
                }
                self.assertEqual(observed, {arm.name for arm in ARMS})

    def test_budget_stops_between_complete_blocks(self) -> None:
        tasks = tuple(
            Task(
                name,
                Path("/repo") / name,
                "HEAD",
                "Fix it.",
                ("test",),
                evaluation_timeout_seconds=5,
                precheck_command=("test",),
            )
            for name in ("one", "two")
        )
        config = BenchmarkConfig(
            model="test-model",
            reasoning_effort="medium",
            repetitions=2,
            seed=1,
            agent_timeout_seconds=1,
            evaluation_timeout_seconds=2,
            codex_command="codex",
            deixis_command=Path("/opt/deixis"),
            deixis_config=Path("/opt/deixis.toml"),
            instruction="Prefer Deixis when available.",
            arms=tuple(
                ARM_BY_NAME[name]
                for name in ("control", "deixis_instructed", "deixis_available")
            ),
            tasks=tasks,
        )

        def result(config, trial, commit, codex_home, output):
            return {
                "trial_id": trial.id,
                "success": True,
                "codex": {"wall_seconds": 1.0, "input_tokens": 2},
            }

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("harness._validate_static"),
            patch("harness._validate_codex_home"),
            patch("harness._resolve_commit", return_value="abc"),
            patch("harness._experiment_metadata", return_value={}),
            patch("harness._run_trial", side_effect=result),
            patch("harness.time.monotonic", side_effect=[0, 0, 95, 95]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            output = Path(directory) / "output"
            run_experiment(config, output, Path(directory), budget_seconds=300)
            schedule = json.loads((output / "schedule.json").read_text(encoding="utf-8"))
            metadata = json.loads((output / "experiment.json").read_text(encoding="utf-8"))
            runs = (output / "runs.jsonl").read_text(encoding="utf-8").splitlines()

        self.assertEqual([entry["repetition"] for entry in schedule], [1] * 6 + [2] * 6)
        self.assertEqual(
            [json.loads(run)["trial_id"] for run in runs],
            [entry["trial_id"] for entry in schedule[:3]],
        )
        self.assertEqual(metadata["budget_seconds"], 300)
        self.assertEqual(metadata["completed_blocks"], 1)
        self.assertEqual(metadata["completed_trials"], 3)
        self.assertEqual(metadata["next_trial_id"], schedule[3]["trial_id"])
        self.assertEqual(metadata["stop_reason"], "budget")


class CommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = BenchmarkConfig(
            model="test-model",
            reasoning_effort="high",
            repetitions=1,
            seed=1,
            agent_timeout_seconds=900,
            evaluation_timeout_seconds=300,
            codex_command="codex",
            deixis_command=Path("/opt/deixis"),
            deixis_config=Path("/opt/deixis.toml"),
            instruction="Use typed LSP tools when available.",
            arms=tuple(ARMS),
            tasks=(),
        )

    def test_control_has_no_mcp_or_treatment_instruction(self) -> None:
        command = build_codex_command(
            self.config, ARM_BY_NAME["control"], Path("/work/tree")
        )
        rendered = "\n".join(command)

        self.assertIn("--ignore-user-config", command)
        self.assertIn("--ephemeral", command)
        self.assertNotIn("mcp_servers.deixis", rendered)
        self.assertNotIn("developer_instructions", rendered)

    def test_discovery_arm_registers_deixis_without_instructions(self) -> None:
        command = build_codex_command(
            self.config, ARM_BY_NAME["deixis_available"], Path("/work/tree")
        )

        self.assertIn("mcp_servers.deixis.required=true", command)
        self.assertFalse(any(arg.startswith("developer_instructions=") for arg in command))

    def test_instructed_deixis_arm_configures_both_factors(self) -> None:
        worktree = Path("/work/tree")
        command = build_codex_command(self.config, ARMS[3], worktree)
        overrides = tomllib.loads(
            "\n".join(
                value
                for option, value in zip(command, command[1:])
                if option == "-c"
            )
        )
        deixis = overrides["mcp_servers"]["deixis"]

        self.assertEqual(deixis["command"], str(self.config.deixis_command))
        self.assertEqual(
            deixis["args"],
            ["--root", str(worktree), "--config", str(self.config.deixis_config)],
        )
        self.assertIs(deixis["required"], True)
        self.assertEqual(
            overrides["developer_instructions"], self.config.instruction
        )

    def test_command_forces_chatgpt_authentication(self) -> None:
        command = build_codex_command(self.config, ARMS[0], Path("/work/tree"))

        self.assertIn('forced_login_method="chatgpt"', command)

    def test_environment_removes_usage_billed_api_credentials(self) -> None:
        task = Task("one", Path("/repo"), "HEAD", "Fix it", ("test",))
        authentication_directory = Path("/codex-home")

        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "do-not-use",
                "AZURE_OPENAI_API_KEY": "do-not-use",
                "CODEX_API_KEY": "do-not-use",
            },
        ):
            environment = _task_environment(
                self.config, task, authentication_directory
            )

        self.assertNotIn("OPENAI_API_KEY", environment)
        self.assertNotIn("AZURE_OPENAI_API_KEY", environment)
        self.assertNotIn("CODEX_API_KEY", environment)
        self.assertEqual(environment["CODEX_HOME"], str(authentication_directory))

    def test_codex_home_requires_chatgpt_authentication(self) -> None:
        with (
            tempfile.TemporaryDirectory() as temporary_directory,
            patch("harness.subprocess.run") as run,
        ):
            run.return_value = subprocess.CompletedProcess(
                args=["codex", "login", "status"],
                returncode=0,
                stdout="Logged in using an API key\n",
                stderr="",
            )

            with self.assertRaisesRegex(BenchmarkError, "ChatGPT"):
                _validate_codex_home(Path(temporary_directory), "codex")

    def test_instruction_overrides_cannot_contaminate_the_control(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "AGENTS.override.md").write_text(
                "Prefer Deixis when available.", encoding="utf-8"
            )
            with self.assertRaisesRegex(BenchmarkError, r"AGENTS\.override\.md"):
                _validate_codex_home(root, "codex")
            with self.assertRaisesRegex(BenchmarkError, r"AGENTS\.override\.md"):
                _check_worktree_contamination(root)

    def test_authentication_check_hides_api_credentials(self) -> None:
        with (
            tempfile.TemporaryDirectory() as temporary_directory,
            patch.dict(
                os.environ,
                {
                    "OPENAI_API_KEY": "do-not-use",
                    "CODEX_API_KEY": "do-not-use",
                },
            ),
            patch("harness.subprocess.run") as run,
        ):
            run.return_value = subprocess.CompletedProcess(
                args=["codex", "login", "status"],
                returncode=0,
                stdout="Logged in using ChatGPT\n",
                stderr="",
            )

            _validate_codex_home(Path(temporary_directory), "codex")

        environment = run.call_args.kwargs["env"]
        self.assertNotIn("OPENAI_API_KEY", environment)
        self.assertNotIn("CODEX_API_KEY", environment)
        self.assertEqual(environment["CODEX_HOME"], temporary_directory)


class EventMetricTests(unittest.TestCase):
    def test_extracts_usage_and_elapsed_tool_metrics(self) -> None:
        events = [
            {
                "elapsed_seconds": 1.0,
                "event": {
                    "type": "item.started",
                    "item": {
                        "id": "call-1",
                        "type": "mcp_tool_call",
                        "server": "deixis",
                        "tool": "definition",
                    },
                },
            },
            {
                "elapsed_seconds": 1.75,
                "event": {
                    "type": "item.completed",
                    "item": {
                        "id": "call-1",
                        "type": "mcp_tool_call",
                        "server": "deixis",
                        "tool": "definition",
                        "status": "completed",
                    },
                },
            },
            {
                "elapsed_seconds": 2.5,
                "event": {
                    "type": "item.completed",
                    "item": {"id": "edit-1", "type": "file_change"},
                },
            },
            {
                "elapsed_seconds": 3.0,
                "event": {
                    "type": "turn.completed",
                    "usage": {
                        "input_tokens": 100,
                        "cached_input_tokens": 40,
                        "output_tokens": 20,
                        "reasoning_output_tokens": 5,
                    },
                },
            },
        ]

        metrics = collect_event_metrics(events)

        self.assertEqual(metrics["input_tokens"], 100)
        self.assertEqual(metrics["uncached_input_tokens"], 60)
        self.assertEqual(metrics["output_tokens"], 20)
        self.assertEqual(metrics["reasoning_output_tokens"], 5)
        self.assertEqual(metrics["mcp_call_count"], 1)
        self.assertEqual(metrics["mcp_failure_count"], 0)
        self.assertAlmostEqual(metrics["time_to_first_edit_seconds"], 2.5)
        self.assertEqual(
            metrics["mcp_calls"],
            [
                {
                    "id": "call-1",
                    "server": "deixis",
                    "tool": "definition",
                    "status": "completed",
                    "outcome": "succeeded",
                    "started_seconds": 1.0,
                    "completed_seconds": 1.75,
                    "elapsed_seconds": 0.75,
                }
            ],
        )

    def test_missing_usage_is_explicit(self) -> None:
        metrics = collect_event_metrics([])

        self.assertIsNone(metrics["input_tokens"])
        self.assertIsNone(metrics["uncached_input_tokens"])
        self.assertEqual(metrics["mcp_calls"], [])

    def test_records_tool_outcomes_from_terminal_events(self) -> None:
        def event(phase: str, item_id: str, kind: str, status: str, **fields) -> dict:
            return {
                "type": f"item.{phase}",
                "item": {"id": item_id, "type": kind, "status": status, **fields},
            }

        events = [
            event("completed", "empty", "mcp_tool_call", "completed", result={"content": []}),
            event("completed", "failed", "mcp_tool_call", "failed", result={"content": []}),
            event("started", "pending", "mcp_tool_call", "in_progress"),
            event("started", "cmd", "command_execution", "in_progress", command="rg missing"),
            event("completed", "cmd", "command_execution", "completed", exit_code=1),
            event("completed", "edit", "file_change", "failed", changes=[]),
        ]
        metrics = collect_event_metrics(
            {"event": record, "elapsed_seconds": second}
            for second, record in enumerate(events)
        )
        self.assertEqual(
            {call["id"]: call["outcome"] for call in metrics["mcp_calls"]},
            {"empty": "succeeded", "failed": "failed", "pending": "unknown"},
        )
        self.assertEqual(metrics["mcp_failure_count"], 1)
        self.assertEqual(len(metrics["command_executions"]), 1)
        command = metrics["command_executions"][0]
        self.assertEqual(command["command"], "rg missing")
        self.assertEqual(command["exit_code"], 1)
        self.assertEqual(command["outcome"], "failed")
        self.assertEqual(command["elapsed_seconds"], 1)
        self.assertEqual(metrics["file_changes"][0]["outcome"], "failed")

    def test_codex_capture_timestamps_events_and_preserves_raw_jsonl(self) -> None:
        script = """
import json
import sys
sys.stdin.read()
print(json.dumps({"type": "turn.started"}), flush=True)
print(json.dumps({
    "type": "turn.completed",
    "usage": {
        "input_tokens": 12,
        "cached_input_tokens": 2,
        "output_tokens": 3,
        "reasoning_output_tokens": 1,
    },
}), flush=True)
"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            artifacts = Path(temporary_directory)

            result = _run_codex(
                [sys.executable, "-c", script],
                "test prompt",
                artifacts,
                dict(os.environ),
                10,
                artifacts,
            )

            self.assertEqual(result["exit_code"], 0)
            self.assertFalse(result["timed_out"])
            self.assertEqual(result["input_tokens"], 12)
            self.assertEqual(result["uncached_input_tokens"], 10)
            raw_events = (artifacts / "events.jsonl").read_text(encoding="utf-8")
            timed_events = (artifacts / "events-timed.jsonl").read_text(
                encoding="utf-8"
            )
            self.assertIn('"type": "turn.completed"', raw_events)
            self.assertIn('"elapsed_seconds"', timed_events)


class SummaryTests(unittest.TestCase):
    def test_summarizes_arms_and_paired_effects(self) -> None:
        def result(arm: str, success: bool, wall: float, tokens: int):
            return {
                "task_id": "task",
                "repetition": 1,
                "arm": arm,
                "success": success,
                "codex": {
                    "wall_seconds": wall,
                    "timed_out": False,
                    "input_tokens": tokens,
                    "output_tokens": 10,
                    "mcp_call_count": 1 if "deixis" in arm else 0,
                },
            }

        summary = summarize_results(
            [
                result("control", False, 20.0, 90),
                result("deixis_available", True, 10.0, 40),
                result("instruction_only", False, 20.0, 90),
                result("deixis_instructed", True, 10.0, 40),
            ]
        )

        rows = {row["arm"]: row for row in summary["arms"]}
        self.assertEqual(rows["control"]["solve_rate"], 0.0)
        self.assertEqual(rows["deixis_available"]["solve_rate"], 1.0)
        comparisons = {
            comparison["name"]: comparison
            for comparison in summary["paired_comparisons"]
        }
        self.assertEqual(
            comparisons["availability_neutral"]["solve_rate_difference"],
            1.0,
        )
        self.assertEqual(
            comparisons["instruction_with_deixis"][
                "median_token_ratio_when_both_solved"
            ],
            1.0,
        )
        self.assertEqual(comparisons["deployment_from_control"]["pairs"], 1)

    def test_reports_usage_coverage_and_counts_tool_outcomes(self) -> None:
        def trial(repetition: int, codex: dict) -> dict:
            return {
                "task_id": "task",
                "arm": "deixis_available",
                "repetition": repetition,
                "success": repetition == 1,
                "codex": codex,
            }

        complete = trial(
            1,
            {
                "input_tokens": 12,
                "cached_input_tokens": 3,
                "output_tokens": 4,
                "mcp_calls": [
                    {"server": "deixis", "tool": "hover", "outcome": "succeeded"},
                    {"server": "deixis", "tool": "hover", "outcome": "failed"},
                ],
            },
        )
        interrupted = trial(
            2,
            {
                "timed_out": True,
                "mcp_calls": [{"server": "deixis", "tool": "hover", "status": None}],
                "command_executions": [{"outcome": "succeeded"}],
            },
        )
        (row,) = summarize_results([complete, interrupted])["arms"]

        self.assertEqual(row["deixis_used_runs"], 2)
        self.assertEqual(row["mcp_observed_runs"], 2)
        self.assertEqual(row["token_usage"]["input_tokens"], {"tokens": 12, "runs": 1})
        self.assertEqual(row["token_complete_runs"], 1)
        self.assertIsNone(row["tokens_per_solve"])
        command, hover = row["tool_activity"]
        self.assertEqual(command["kind"], "command_execution")
        self.assertEqual(command["succeeded"], 1)
        self.assertEqual(hover["tool"], "hover")
        self.assertEqual(
            [hover[key] for key in ("succeeded", "failed", "unknown")], [1, 1, 1]
        )


class TrialTests(unittest.TestCase):
    def test_trial_uses_detached_worktree_and_captures_patch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            repository = root / "repository"
            repository.mkdir()
            subprocess.run(["git", "init", "--quiet"], cwd=repository, check=True)
            subprocess.run(
                ["git", "config", "user.name", "Benchmark Test"],
                cwd=repository,
                check=True,
            )
            subprocess.run(
                ["git", "config", "user.email", "benchmark@example.invalid"],
                cwd=repository,
                check=True,
            )
            (repository / "value.txt").write_text("old\n", encoding="utf-8")
            (repository / ".gitignore").write_text("/build-output/\n", encoding="utf-8")
            subprocess.run(
                ["git", "add", "value.txt", ".gitignore"],
                cwd=repository,
                check=True,
            )
            subprocess.run(
                ["git", "commit", "--quiet", "-m", "fixture"],
                cwd=repository,
                check=True,
            )
            commit = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=repository,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            task = Task(
                id="fixture",
                repository=repository,
                revision=commit,
                prompt="Change old to new.",
                evaluation_command=(
                    sys.executable,
                    "-c",
                    (
                        "from pathlib import Path; "
                        "raise SystemExit(Path('value.txt').read_text() != 'new\\n')"
                    ),
                ),
            )
            config = BenchmarkConfig(
                model="test-model",
                reasoning_effort="medium",
                repetitions=1,
                seed=1,
                agent_timeout_seconds=10,
                evaluation_timeout_seconds=10,
                codex_command="codex",
                deixis_command=root / "deixis",
                deixis_config=root / "deixis.toml",
                instruction="Use typed LSP tools when available.",
                arms=(ARMS[0],),
                tasks=(task,),
            )
            fake_codex = """
import json
import sys
from pathlib import Path
sys.stdin.read()
Path("value.txt").write_text("new\\n")
Path("build-output").mkdir()
Path("build-output/cache").write_text("large generated artifact\\n")
print(json.dumps({
    "type": "turn.completed",
    "usage": {
        "input_tokens": 12,
        "cached_input_tokens": 2,
        "output_tokens": 3,
        "reasoning_output_tokens": 1,
    },
}), flush=True)
"""
            output = root / "output"
            output.mkdir()
            codex_home = root / "codex-home"
            codex_home.mkdir()

            with patch(
                "harness.build_codex_command",
                return_value=[sys.executable, "-c", fake_codex],
            ):
                result = _run_trial(
                    config,
                    build_schedule((task,), (ARMS[0],), 1, 1)[0],
                    commit,
                    codex_home,
                    output,
                )

            self.assertTrue(result["success"])
            self.assertEqual(result["codex"]["input_tokens"], 12)
            patch_text = (Path(result["artifact_directory"]) / "patch.diff").read_text(
                encoding="utf-8"
            )
            self.assertIn("+new", patch_text)
            worktree = Path(result["artifact_directory"]) / "worktree"
            self.assertTrue(worktree.is_dir())
            self.assertFalse((worktree / "build-output").exists())


if __name__ == "__main__":
    unittest.main()
