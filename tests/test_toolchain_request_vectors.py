"""Check the Worker's intake toolchain mirror against the Python it mirrors.

The Worker (server/src/toolchain-request.ts, server/src/toml-subset.ts) must
never refuse a submission that leanprover/lean-eval's
scripts/select_submission_toolchain.py accepts. Its Vitest suite asserts its
own outputs against the vectors below; these tests assert the same vectors
against Python, so the two sides are tied together by the checked-in fixtures.

The selector comparison needs a lean-eval checkout. Set LEAN_EVAL_ROOT to one
to run it, as .github/workflows/toolchain-selector-drift.yml does against
lean-eval main; it builds each vector as a git commit, fetches it the way
scripts/fetch_submission.py does, and runs the selector on the archive.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "server/test/fixtures"
TOML_VECTORS = json.loads((FIXTURES / "toml-subset-vectors-v1.json").read_text())
REQUEST_VECTORS = json.loads((FIXTURES / "toolchain-request-vectors-v1.json").read_text())
SELECTOR_SCRIPTS = ("select_submission_toolchain.py", "prepare_toolchain.py", "problem_configurations.py")


def simple_root(document: dict) -> dict:
    """The root values the Worker's TOML subset reports: no tables or nested arrays."""
    return {key: value for key, value in document.items()
            if not isinstance(value, dict)
            and not (isinstance(value, list) and any(isinstance(item, (dict, list)) for item in value))}


def git(*arguments: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=vectors", "-c", "user.email=vectors@example.invalid",
         "-c", "init.defaultBranch=main", *arguments],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def benchmark_root(directory: Path, scripts: Path) -> Path:
    benchmark = REQUEST_VECTORS["benchmark"]
    root = directory / "benchmark"
    (root / "scripts").mkdir(parents=True)
    for name in SELECTOR_SCRIPTS:
        shutil.copy(scripts / name, root / "scripts" / name)
    (root / "supported-toolchains.json").write_text(json.dumps(benchmark["registry"]))
    for path, pin in benchmark["toolchains"].items():
        (root / path).mkdir(parents=True)
        (root / path / "lean-toolchain").write_text(pin)
        (root / path / "lakefile.toml").write_text('name = "benchmark"\n')
        (root / path / "lake-manifest.json").write_text("{}\n")
    (root / "manifests/problems").mkdir(parents=True)
    for problem, data in benchmark["problems"].items():
        text = f'id = "{problem}"\nmodule = "Vectors.{problem}"\n'
        if data["supported_configurations"] is not None:
            text += f"supported_configurations = {json.dumps(data['supported_configurations'])}\n"
        text += data.get("manifest_extra", "")
        (root / f"manifests/problems/{problem}.toml").write_text(text)
        (root / "generated" / problem).mkdir(parents=True)
        (root / "generated" / problem / "Submission.lean").write_text(data["stub"])
    return root


def source_archive(directory: Path, files: dict) -> Path:
    repository = directory / "repository"
    repository.mkdir()
    for path, entry in files.items():
        target = repository / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if entry["mode"] == "120000":
            os.symlink(entry["content"], target)
        else:
            target.write_bytes(entry["content"].encode(entry.get("worktree_encoding", "utf-8")))
    git("init", "-q", cwd=repository)
    git("add", "-A", cwd=repository)
    git("commit", "-q", "--allow-empty", "-m", "vector", cwd=repository)
    commit = git("rev-parse", "HEAD", cwd=repository)
    source = directory / "source"
    source.mkdir()
    git("init", "-q", cwd=source)
    git("remote", "add", "origin", str(repository), cwd=source)
    git("fetch", "-q", "--depth=1", "origin", commit, cwd=source)
    git("checkout", "-q", "FETCH_HEAD", cwd=source)
    archive = directory / "source.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        handle.add(source, arcname=source.name)
    return archive


class ToolchainRequestVectorTests(unittest.TestCase):
    def test_every_document_the_worker_reads_is_read_identically_by_tomllib(self):
        accepted = 0
        for case in TOML_VECTORS["cases"]:
            if case["subset_root"] is None:
                continue
            accepted += 1
            with self.subTest(text=case["text"][:60]):
                self.assertEqual(simple_root(tomllib.loads(case["text"])), case["subset_root"])
        self.assertGreater(accepted, 10)

    def test_the_worker_only_refuses_what_the_selector_refuses(self):
        for case in REQUEST_VECTORS["cases"]:
            with self.subTest(case=case["name"]):
                if case["expected"] == "reject":
                    self.assertEqual(case["python"], "reject")

    def test_recorded_selector_outcomes(self):
        checkout = os.environ.get("LEAN_EVAL_ROOT")
        if not checkout:
            # The drift workflow sets this so a missing checkout cannot pass silently.
            self.assertNotEqual(os.environ.get("LEAN_EVAL_SELECTOR_REQUIRED"), "true")
            self.skipTest("set LEAN_EVAL_ROOT to a leanprover/lean-eval checkout")
        scripts = Path(checkout) / "scripts"
        for case in REQUEST_VECTORS["cases"]:
            with self.subTest(case=case["name"]), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                benchmark = benchmark_root(directory, scripts)
                archive = source_archive(directory, case["files"])
                result = subprocess.run(
                    [sys.executable, str(benchmark / "scripts/select_submission_toolchain.py"),
                     "--source-tar", str(archive), "--problem", case["problem"]],
                    cwd=benchmark, capture_output=True, text=True, check=False,
                )
                self.assertIn(result.returncode, (0, 3), result.stderr)
                self.assertEqual("accept" if result.returncode == 0 else "reject", case["python"], result.stderr)


if __name__ == "__main__":
    unittest.main()
