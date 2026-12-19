from __future__ import annotations

import contextlib
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_server_result_receipt as server_receipt  # noqa: E402
from build_result_receipt import ReceiptError  # noqa: E402
from results_schema import canonical_file_bytes, result_id  # noqa: E402

SUBMISSION_ID = "0198abcd-1111-7000-8000-000000000001"
OTHER_SUBMISSION_ID = "0198abcd-2222-7000-8000-000000000002"
ISSUE_BENCHMARK = "1" * 40
SERVER_BENCHMARK = "2" * 40
SOURCE_REF = "b" * 40


def _git(root: pathlib.Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _record(*, intake: dict[str, object], benchmark_commit: str) -> dict[str, object]:
    return {
        "result_id": result_id("alice", "Example Model", "two_plus_two", 1),
        "problem_id": "two_plus_two",
        "statement_revision": 1,
        "declared_model": "Example Model",
        "accepted_at": "2026-08-23T02:00:00Z",
        "benchmark_commit": benchmark_commit,
        "intake": intake,
        "submission": {
            "kind": "github_repo",
            "repo": "alice/proofs",
            "ref": SOURCE_REF,
            "public": False,
        },
        "production_metadata": {},
    }


class ServerResultReceiptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._directory.name)
        _git(self.root, "init", "--quiet", "--initial-branch=main")
        _git(self.root, "config", "user.name", "Test")
        _git(self.root, "config", "user.email", "test@example.invalid")
        self.results_file = self.root / "results" / "alice.json"
        self.results_file.parent.mkdir()

    def tearDown(self) -> None:
        self._directory.cleanup()

    def _commit_row(self, record: dict[str, object]) -> str:
        self.results_file.write_bytes(canonical_file_bytes({
            "schema_version": 2,
            "user": "Alice",
            "results": [record],
        }))
        _git(self.root, "add", "results")
        _git(self.root, "commit", "--quiet", "-m", "record")
        return _git(self.root, "rev-parse", "HEAD")

    def _unrelated_commit(self) -> str:
        (self.root / "README.md").write_text("unrelated\n", encoding="utf-8")
        _git(self.root, "add", "README.md")
        _git(self.root, "commit", "--quiet", "-m", "unrelated")
        return _git(self.root, "rev-parse", "HEAD")

    def _arguments(self, result_commit: str, **overrides: object) -> dict[str, object]:
        return {
            "results_file": self.results_file,
            "results_root": self.root,
            "submission_id": SUBMISSION_ID,
            "user": "alice",
            "declared_model": "Example Model",
            "problem_id": "two_plus_two",
            "statement_revision": 1,
            "benchmark_commit": SERVER_BENCHMARK,
            "result_branch": "main",
            "result_commit": result_commit,
            "occurred_at": "2026-10-07T11:50:52.997Z",
            **overrides,
        }

    def _cli(
        self, result_commit: str, benchmark_commit: str = SERVER_BENCHMARK
    ) -> tuple[int, pathlib.Path, pathlib.Path]:
        output = self.root.parent / f"{self.root.name}-receipt.json"
        disposition = self.root.parent / f"{self.root.name}-disposition.json"
        self.addCleanup(output.unlink, missing_ok=True)
        self.addCleanup(disposition.unlink, missing_ok=True)
        with contextlib.redirect_stderr(io.StringIO()):
            status = server_receipt.main([
                "--results-file", str(self.results_file),
                "--results-root", str(self.root),
                "--submission-id", SUBMISSION_ID,
                "--user", "alice",
                "--declared-model", "Example Model",
                "--problem-id", "two_plus_two",
                "--statement-revision", "1",
                "--benchmark-commit", benchmark_commit,
                "--result-branch", "main",
                "--result-commit", result_commit,
                "--occurred-at", "2026-10-07T11:50:52.997Z",
                "--output", str(output),
                "--disposition-output", str(disposition),
            ])
        return status, output, disposition

    def test_binds_row_written_for_this_submission(self) -> None:
        commit = self._commit_row(_record(
            intake={"kind": "server", "submission_id": SUBMISSION_ID},
            benchmark_commit=SERVER_BENCHMARK,
        ))
        built = server_receipt.build_server_receipt(**self._arguments(commit))
        self.assertEqual(built["submission_id"], SUBMISSION_ID)
        self.assertEqual(built["result_commit"], commit)

    def test_retry_binds_own_row_at_later_unchanged_head(self) -> None:
        self._commit_row(_record(
            intake={"kind": "server", "submission_id": SUBMISSION_ID},
            benchmark_commit=SERVER_BENCHMARK,
        ))
        head = self._unrelated_commit()
        built = server_receipt.build_server_receipt(**self._arguments(head))
        self.assertEqual(built["result_commit"], head)

    def test_existing_issue_row_is_not_bound_by_later_server_run(self) -> None:
        # An issue-lane row is recorded first for the same owner, model,
        # problem and revision. A later server run of the same source evaluates
        # at a different benchmark, its recorder finds the row and writes
        # nothing, and HEAD advances through an unrelated commit.
        self._commit_row(_record(
            intake={"kind": "issue", "issue_number": 1},
            benchmark_commit=ISSUE_BENCHMARK,
        ))
        head = self._unrelated_commit()
        with self.assertRaises(server_receipt.ProvenanceMismatch) as raised:
            server_receipt.build_server_receipt(**self._arguments(head))
        self.assertEqual(
            raised.exception.reasons,
            ["intake_kind_mismatch", "benchmark_commit_mismatch"],
        )

        status, output, disposition = self._cli(head)
        self.assertEqual(status, server_receipt.EXIT_NOT_BOUND)
        self.assertFalse(output.exists())
        self.assertEqual(json.loads(disposition.read_text(encoding="utf-8")), {
            "schema_version": 1,
            "disposition": "existing_result_not_bound",
            "submission_id": SUBMISSION_ID,
            "result_id": result_id("alice", "Example Model", "two_plus_two", 1),
            "reasons": ["intake_kind_mismatch", "benchmark_commit_mismatch"],
        })
        self.assertNotIn(head, disposition.read_text(encoding="utf-8"))

    def test_issue_row_is_not_bound_even_at_matching_benchmark(self) -> None:
        commit = self._commit_row(_record(
            intake={"kind": "issue", "issue_number": 1},
            benchmark_commit=SERVER_BENCHMARK,
        ))
        with self.assertRaises(server_receipt.ProvenanceMismatch) as raised:
            server_receipt.build_server_receipt(**self._arguments(commit))
        self.assertEqual(raised.exception.reasons, ["intake_kind_mismatch"])

    def test_other_server_submission_row_is_not_bound(self) -> None:
        commit = self._commit_row(_record(
            intake={"kind": "server", "submission_id": OTHER_SUBMISSION_ID},
            benchmark_commit=SERVER_BENCHMARK,
        ))
        with self.assertRaises(server_receipt.ProvenanceMismatch) as raised:
            server_receipt.build_server_receipt(**self._arguments(commit))
        self.assertEqual(raised.exception.reasons, ["submission_id_mismatch"])

    def test_own_row_at_other_benchmark_is_not_bound(self) -> None:
        commit = self._commit_row(_record(
            intake={"kind": "server", "submission_id": SUBMISSION_ID},
            benchmark_commit=ISSUE_BENCHMARK,
        ))
        with self.assertRaises(server_receipt.ProvenanceMismatch) as raised:
            server_receipt.build_server_receipt(**self._arguments(commit))
        self.assertEqual(raised.exception.reasons, ["benchmark_commit_mismatch"])

    def test_result_commit_must_hold_the_receipted_bytes(self) -> None:
        first = self._commit_row(_record(
            intake={"kind": "issue", "issue_number": 1},
            benchmark_commit=ISSUE_BENCHMARK,
        ))
        # Rewrite the working copy only: the bytes no longer match `first`.
        self.results_file.write_bytes(canonical_file_bytes({
            "schema_version": 2,
            "user": "Alice",
            "results": [_record(
                intake={"kind": "server", "submission_id": SUBMISSION_ID},
                benchmark_commit=SERVER_BENCHMARK,
            )],
        }))
        with self.assertRaisesRegex(ReceiptError, "differ from the blob"):
            server_receipt.build_server_receipt(**self._arguments(first))
        with self.assertRaisesRegex(ReceiptError, "does not contain"):
            server_receipt.build_server_receipt(**self._arguments("f" * 40))

    def test_rejects_malformed_benchmark_commit(self) -> None:
        commit = self._commit_row(_record(
            intake={"kind": "server", "submission_id": SUBMISSION_ID},
            benchmark_commit=SERVER_BENCHMARK,
        ))
        with self.assertRaisesRegex(ReceiptError, "benchmark-commit"):
            server_receipt.build_server_receipt(
                **self._arguments(commit, benchmark_commit="main")
            )
        status, output, disposition = self._cli(commit, benchmark_commit="main")
        self.assertEqual(status, 1)
        self.assertFalse(output.exists())
        self.assertFalse(disposition.exists())


if __name__ == "__main__":
    unittest.main()
