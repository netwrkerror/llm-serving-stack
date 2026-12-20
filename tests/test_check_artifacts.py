"""benchmark/check_artifacts.py: what a run directory may put in git.

The rule: run files are committed as text; anything binary, or over 1 MB after gzip, goes
to a release asset with its SHA-256 recorded in the run directory. These tests pin the
classification, the record, and the per-run .gitignore that actually keeps a failing file
out of `git add` -- recording alone would not.
"""
import hashlib
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "benchmark"))

import check_artifacts as ca  # noqa: E402


def make_run(tmp_path: Path) -> Path:
    d = tmp_path / "run-x"
    (d / "prometheus-snapshot" / "01ABC").mkdir(parents=True)
    (d / "transcript.txt").write_text("run dir: benchmark/out/run-x\n" * 50)
    (d / "prometheus-snapshot" / "01ABC" / "index").write_bytes(b"\x00\x01tsdb" * 100)
    (d / "blob.bin").write_bytes(b"\x00" + os.urandom(2048))
    # Incompressible *text*: stays over the limit after gzip.
    (d / "huge.txt").write_text(os.urandom(1_200_000).hex())
    # Highly compressible text well over 1 MB raw, far under it gzipped.
    (d / "repetitive.log").write_text("same line again\n" * 200_000)
    return d


def test_classification(tmp_path):
    d = make_run(tmp_path)
    assets = {a["path"]: a for a in ca.classify(d)}
    assert set(assets) == {"prometheus-snapshot/01ABC/index", "blob.bin", "huge.txt"}
    assert assets["blob.bin"]["reason"] == "binary"
    assert "over the 1 MB limit" in assets["huge.txt"]["reason"]
    assert "transcript.txt" not in assets
    assert "repetitive.log" not in assets, "3 MB of text that gzips to kilobytes is committable"


def test_record_carries_a_verifiable_sha256(tmp_path):
    d = make_run(tmp_path)
    assets = ca.classify(d)
    ca.write_record(d, assets)
    body = (d / ca.RECORD).read_text()
    assert "assets: 3" in body
    want = hashlib.sha256((d / "blob.bin").read_bytes()).hexdigest()
    assert f"path: blob.bin" in body and f"sha256: {want}" in body


def test_gitignore_lists_only_what_the_repo_rule_does_not_already_cover(tmp_path):
    d = make_run(tmp_path)
    ca.write_gitignore(d, ca.classify(d))
    lines = [l for l in (d / ".gitignore").read_text().splitlines() if not l.startswith("#")]
    assert lines == ["/blob.bin", "/huge.txt"], "snapshots are ignored repo-wide already"


def test_all_text_run_gets_a_record_and_no_gitignore(tmp_path):
    d = tmp_path / "run-y"; d.mkdir()
    (d / "report.txt").write_text("succeeded=5\n")
    proc = subprocess.run([sys.executable, str(ROOT / "benchmark" / "check_artifacts.py"), str(d)],
                          capture_output=True, text=True)
    assert proc.returncode == 0 and "all text" in proc.stdout
    assert "assets: 0" in (d / ca.RECORD).read_text()
    assert not (d / ".gitignore").exists()


def test_git_add_of_a_checked_run_stages_no_failing_file(tmp_path):
    """End to end with the repository's real .gitignore: after the check, `git add` of the
    run directory stages the text and none of the three failing files."""
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
    repo = tmp_path / "repo"
    (repo / "benchmark" / "out").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
    (repo / ".gitignore").write_text((ROOT / ".gitignore").read_text())
    d = make_run(repo / "benchmark" / "out")
    subprocess.run([sys.executable, str(ROOT / "benchmark" / "check_artifacts.py"), str(d)],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "add", "benchmark/out"], check=True, env=env)
    staged = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--name-only"],
                            capture_output=True, text=True, env=env).stdout.split()
    names = {Path(s).name for s in staged}
    assert {"transcript.txt", "repetitive.log", "release-assets.txt", ".gitignore"} <= names
    assert not names & {"blob.bin", "huge.txt", "index"}, staged


def test_every_runner_redacts_before_the_marker_and_the_hashes():
    """Redaction rewrites text, so it must come before validate_run writes VALID (whose
    expectations grep that text) and before check_artifacts records hashes."""
    import re
    for runner in sorted((ROOT / "benchmark").glob("run_*.sh")):
        src = runner.read_text()
        red = src.index("scripts/redact_runs.py --apply")
        art = src.index("benchmark/check_artifacts.py")
        val = re.search(r"^validate_run\b", src, re.M)
        assert val, f"{runner.name}: no validate_run call"
        assert red < val.start(), f"{runner.name}: redact must precede validate_run"
        assert red < art, f"{runner.name}: redact must precede the artifact record"
        assert src.count("redact_runs.py --apply") == 1


def test_part3_session_order_and_post_pull_check():
    """In the container: artifact record, then validate, then the manifest, last. Nothing
    there can hold this machine's values, so the entrypoint checks the pulled files
    read-only instead of rewriting them after their marker exists."""
    body = (ROOT / "deploy" / "session_lib.py").read_text()
    body = body[body.index("def run_session"):]
    assert body.index("check_artifacts.py") < body.index("valid = validate(run_dir)") \
        < body.index('"manifest.json").write_text')
    entry = (ROOT / "deploy" / "modal_vllm.py").read_text()
    assert "redact_runs.scan_dir(dest" in entry and "apply=False" in entry
    assert entry.index('manifest["file_count"]') < entry.index("redact_runs.scan_dir(dest")
