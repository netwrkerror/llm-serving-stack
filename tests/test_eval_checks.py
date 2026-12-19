"""The eval's mechanical checks, pinned against the completions that exposed their bugs.

v1 of the eval set (`1bad7ca`) had four checks that disagreed with the hand grades, in
both directions. Each case below is the actual completion a model produced, so a check
that regresses fails on the exact text that fooled it the first time.
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "eval"))

from run import grade, load_prompts, python_check  # noqa: E402

CHECKS = {r["id"]: r["check"] for r in load_prompts(ROOT / "eval" / "prompts.jsonl")}


# --- code-02: the signature regex could not see the broken import above it ----------

BOGUS_IMPORT = (
    "```python\nfrom typing import Add\n\ndef add(a: int, b: int) -> int:\n```\n\n"
    "Note: In Python 3.8+, you can use the built-in `Add` class from the `typing` module."
)
WITH_PASS = "```python\ndef add(a: int, b: int) -> int:\n    pass\n```"
BODYLESS = "def add(a: int, b: int) -> int:"


def test_code_02_fails_code_that_does_not_import():
    """The fast tier's answer. v1 passed it; the author failed it; the import is bogus."""
    assert grade(CHECKS["code-02"], BOGUS_IMPORT) is False


def test_code_02_passes_a_correct_signature_with_pass_body():
    """The balanced tier's answer."""
    assert grade(CHECKS["code-02"], WITH_PASS) is True


def test_code_02_accepts_exactly_what_the_prompt_asks_for():
    """A def with no body is a SyntaxError, and "no body" is the instruction, so a
    trailing `pass` is appended. Nothing else is repaired."""
    assert grade(CHECKS["code-02"], BODYLESS) is True


def test_python_check_still_requires_the_signature():
    """Runnable but wrong must fail — exec alone would pass `x = 1`."""
    assert python_check(CHECKS["code-02"], "x = 1") is False


def test_python_check_repairs_only_a_trailing_block_opener():
    """A SyntaxError anywhere else is the model's problem, not ours to fix."""
    assert python_check(CHECKS["code-02"], "def add(a: int, b: int) -> int:\n  return a +") is False


# --- code-04: a backtick is not whitespace ---------------------------------------------

def test_code_04_accepts_a_backticked_flag():
    """The balanced tier answered `` `-L` `` and v1 marked it FAIL."""
    assert grade(CHECKS["code-04"], "`-L`") is True


def test_code_04_still_rejects_a_wrong_flag():
    """The fast tier answered `--r`."""
    assert grade(CHECKS["code-04"], "--r") is False


# --- code-06: "exactly four digits" needs anchors --------------------------------------

@pytest.mark.parametrize("answer", ["^\\d{4}$", "`^\\d{4}$`", "^[0-9]{4}$"])
def test_code_06_accepts_anchored_forms(answer):
    assert grade(CHECKS["code-06"], answer) is True


@pytest.mark.parametrize("answer", ["\\d{4}", "`\\d{4}`", "```\n\\d{4}\n```"])
def test_code_06_rejects_the_unanchored_form_both_tiers_gave(answer):
    """Deliberately stricter than v1 and than the hand grade: \\d{4} matches inside 12345."""
    assert grade(CHECKS["code-06"], answer) is False


# --- code-08: --oneline is not the only one-line format ------------------------------

@pytest.mark.parametrize("answer", [
    "`git log --format=%s`",        # fast tier, v1 FAIL
    "`git log --format=oneline`",   # balanced tier, v1 FAIL
    "git log --oneline",
    "git log --pretty=oneline",
    "git log --pretty='%h %s'",
])
def test_code_08_accepts_every_one_line_per_commit_form(answer):
    assert grade(CHECKS["code-08"], answer) is True


def test_code_08_rejects_a_multi_line_format():
    assert grade(CHECKS["code-08"], "git log --format=%B") is False


# --- the replay is the evidence; keep it honest ----------------------------------------

def test_v1_run_replays_with_no_disagreement_against_the_author():
    """Replaying v2's checks over v1's stored completions must agree with the author's
    hand grade on every cell whose result changed — except code-06, which v2 makes
    stricter than the author by design. Anything else flipping is a different test."""
    run_dir = ROOT / "benchmark" / "out" / "run-eval-1bad7ca-20261116-174250"
    if not (run_dir / "results.json").is_file():
        pytest.skip("v1 run directory not present on this machine")
    results = json.loads((run_dir / "results.json").read_text())["results"]
    grades = {}
    for line in (ROOT / "eval" / "grades.jsonl").read_text().splitlines():
        g = json.loads(line)
        if g["grader"] == "author" and g["dimension"] == "content":
            grades[(g["prompt_id"], g["tier"])] = g["passed"]

    for r in results:
        check = CHECKS[r["prompt_id"]]
        if check["type"] == "rubric":
            continue
        now = grade(check, r["completion"])
        if now == r["passed"]:
            continue
        key = (r["prompt_id"], r["tier"])
        if r["prompt_id"] == "code-06":
            assert now is False, "code-06 should only ever get stricter"
            continue
        assert grades.get(key) == now, f"{key}: v2 says {now}, author says {grades.get(key)}"
