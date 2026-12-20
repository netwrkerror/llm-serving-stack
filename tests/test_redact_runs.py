"""scripts/redact_runs.py, against a fabricated machine so no real value enters this file.

The fake home is /srv/zed, deliberately outside /Users and /home, so these fixtures do not
themselves trip the pre-commit scan's local-path patterns.

What is pinned: the repo path becomes <repo> as a whole; the Ollama store keeps its
subpath (blob hashes are not local structure); any other home path is replaced whole,
subpath and all; the bare username is caught on its own but not inside other words; host
names are caught with and without .local; a parent folder name surviving as a path
segment is caught; and REDACTIONS.txt never contains an original value.
"""
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import redact_runs as rr  # noqa: E402

FAKE = {
    "home": Path("/srv/zed"),
    "user": "zed",
    "repo": Path("/srv/zed/code/lab/proj"),
    "ollama": Path("/srv/zed/.ollama/models"),
    "hosts": ["Zeds-Laptop", "zlap"],
    "parents": ["code", "lab"],
}
RULES = rr.build_rules(FAKE)


def red(text):
    return rr.redact_text(text, RULES)


def test_repo_path_becomes_repo_placeholder_whole():
    out, c = red("run dir: /srv/zed/code/lab/proj/benchmark/out/run-1\n")
    assert out == "run dir: <repo>/benchmark/out/run-1\n"
    assert c == Counter({"<repo>": 1})


def test_ollama_store_keeps_its_subpath():
    out, _ = red("loading /srv/zed/.ollama/models/blobs/sha256-abc\n")
    assert out == "loading <ollama-models>/blobs/sha256-abc\n"


def test_other_home_paths_are_replaced_whole_with_no_subpath():
    out, c = red("saved to /srv/zed/Documents/secret/notes.txt here\n")
    assert out == "saved to <local-path> here\n"
    assert c["<local-path>"] == 1


def test_tilde_and_home_forms():
    out, _ = red("cache ~/.cache/x and $HOME/.ollama too\n")
    assert out == "cache <local-path> and <local-path> too\n"


def test_bare_username_is_caught_but_not_inside_other_words():
    out, c = red("com.docke 38181 zed 140u IPv6 TCP *:8000 (LISTEN)\nzedx and xzed stay\n")
    assert out.startswith("com.docke 38181 <user> 140u")
    assert "zedx and xzed stay" in out
    assert c["<user>"] == 1


def test_hostnames_with_and_without_local_suffix():
    out, c = red("from Zeds-Laptop.local and zlap; not zlapdash\n")
    assert out == "from <host> and <host>; not zlapdash\n"
    assert c["<host>"] == 2


def test_parent_folder_as_path_segment_is_caught():
    out, _ = red("odd: /code/thing and /lab/other but not /labs/x\n")
    assert out == "odd: /<local-path>/thing and /<local-path>/other but not /labs/x\n"


def test_redactions_file_lists_counts_and_no_original_values(tmp_path):
    d = tmp_path / "run-x"; d.mkdir()
    (d / "transcript.txt").write_text("run dir: /srv/zed/code/lab/proj/benchmark/out/run-x\n"
                                      "owner zed\n")
    (d / "binary.bin").write_bytes(b"\x00/srv/zed/code\x00")
    per_file = rr.scan_dir(d, RULES, apply=True)
    rr.write_redactions(d, per_file)
    body = (d / "REDACTIONS.txt").read_text()
    assert "transcript.txt: <repo>=1, <user>=1" in body
    assert "zed" not in body and "/srv" not in body, "no original value may appear"
    assert (d / "binary.bin").read_bytes() == b"\x00/srv/zed/code\x00", "binaries untouched"
    assert "<repo>/benchmark/out/run-x" in (d / "transcript.txt").read_text()


def test_check_mode_changes_nothing(tmp_path):
    d = tmp_path / "run-y"; d.mkdir()
    (d / "t.txt").write_text("/srv/zed/code/lab/proj\n")
    per_file = rr.scan_dir(d, RULES, apply=False)
    assert per_file["t.txt"]["<repo>"] == 1
    assert (d / "t.txt").read_text() == "/srv/zed/code/lab/proj\n"
    assert not (d / "REDACTIONS.txt").exists()


def test_local_values_derives_from_this_machine_without_hardcoding():
    v = rr.local_values(ROOT)
    assert v["repo"] == ROOT.resolve()
    assert v["user"] and v["home"].is_dir()
    src = (ROOT / "scripts" / "redact_runs.py").read_text()
    for value in (v["user"], str(v["home"]), *v["hosts"]):
        assert value not in src, f"a local value is hardcoded in the tool: {value!r}"
