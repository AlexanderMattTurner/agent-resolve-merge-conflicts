"""Tests for the RELOCATION detector and the notice it feeds a shard.

The shape: one side moves a file's body to a new path and leaves a launcher at
the old one, so git rename detection cannot fire and the whole file conflicts.
Each case builds a real scratch repo, drives the merge through actual git, and
calls the module in-process against that tree.
"""

import os
import subprocess
import sys
from pathlib import Path

from tests._helpers import commit_files, git_env, git_out, init_test_repo
from tests._resolver_helpers import load_script

relocation = load_script(".github/resolver/auto-resolve/_relocation.py")
sys.path.insert(0, str(Path.cwd() / ".github/resolver/auto-resolve"))
prompts = load_script(".github/resolver/auto-resolve/prompts.py")

_OLD_PATH = "sbx-kit/image/lib/egress_filter.py"
_NEW_PATH = "pkg/src/egress_gateway/egress_filter.py"
_LAUNCHER = (
    '"""Start the egress gateway from the package beside this file."""\n'
    "\nfrom egress_gateway.egress_filter import main\n"
    '\nif __name__ == "__main__":\n    main()\n'
)
_SHARED_HEADER = [
    "# Copyright the glovebox authors. All rights reserved.",
    "from egress_gateway.policy_document import configured_policy",
    "from egress_gateway.host_match import granting_entries",
]


def _body(marker: str) -> str:
    """A file long and distinctive enough to be recognised at a new path."""
    lines = list(_SHARED_HEADER)
    lines += [f"def handler_number_{n}(request, policy, upstream):" for n in range(60)]
    lines += [
        f"    return rule_on_the_request({n}, policy, upstream)" for n in range(60)
    ]
    lines.append(f"# {marker}")
    return "\n".join(lines) + "\n"


def _merge(repo: Path, ref: str) -> None:
    subprocess.run(
        ["git", "merge", "--no-commit", ref],
        cwd=repo,
        env=git_env(),
        capture_output=True,
        check=False,
    )


def _moved(path: str, destination: str) -> "relocation.Relocation":
    """A Relocation as `relocation_for` builds one, for the prompt-only cases."""
    return relocation.Relocation(
        path=path,
        destination=destination,
        stub_side="this PR",
        stranded_side="the base branch",
        stub_stage=":2",
        stub_ref="HEAD",
        stranded_stage=":3",
        stranded_ref="MERGE_HEAD",
    )


def _facts(paths: list[str]):
    return relocation._merge_facts(paths)  # noqa: SLF001


def _repo_with_the_move_on(tmp_path: Path, mover: str) -> Path:
    """A repo mid-merge where MOVER ("checked-out" or "merged-in") is the side
    that moved the body away and left a launcher behind."""
    repo = tmp_path / "repo"
    init_test_repo(repo)
    commit_files(repo, {_OLD_PATH: _body("base")}, "add the filter")
    git_out(repo, "checkout", "-q", "-b", "other")
    commit_files(repo, {_OLD_PATH: _body("edited on the other side")}, "edit it")
    git_out(repo, "checkout", "-q", "main")
    commit_files(
        repo, {_OLD_PATH: _LAUNCHER, _NEW_PATH: _body("base")}, "move into a package"
    )
    if mover == "merged-in":
        git_out(repo, "checkout", "-q", "other")
        _merge(repo, "main")
    else:
        _merge(repo, "other")
    return repo


def test_names_the_path_the_body_moved_to(tmp_path, monkeypatch):
    """The shape agent-glovebox #5289 hit: a launcher at the old path defeats
    rename detection, so the detector has to find the new home itself."""
    repo = _repo_with_the_move_on(tmp_path, "checked-out")
    monkeypatch.chdir(repo)
    assert _OLD_PATH in git_out(repo, "diff", "--name-only", "--diff-filter=U")

    found = relocation.relocation_for(_OLD_PATH, _facts([_OLD_PATH]))

    assert found is not None
    assert found.destination == _NEW_PATH
    assert found.stub_side == "this PR"
    assert found.stranded_side == "the base branch"


def test_the_mover_is_named_whichever_side_it_is(tmp_path, monkeypatch):
    """The same move arriving from the OTHER side: the two labels must swap, or
    the notice tells the wrong side to port its work."""
    repo = _repo_with_the_move_on(tmp_path, "merged-in")
    monkeypatch.chdir(repo)

    found = relocation.relocation_for(_OLD_PATH, _facts([_OLD_PATH]))

    assert found is not None
    assert found.destination == _NEW_PATH
    assert found.stub_side == "the base branch"
    assert found.stranded_side == "this PR"


def test_an_ordinary_conflict_is_not_a_relocation(tmp_path, monkeypatch):
    """Both sides editing one file must not be read as a move: a false positive
    tells the shard one side is redundant."""
    repo = tmp_path / "repo"
    init_test_repo(repo)
    commit_files(repo, {_OLD_PATH: _body("base")}, "add the filter")
    git_out(repo, "checkout", "-q", "-b", "other")
    commit_files(repo, {_OLD_PATH: _body("edited on the other side")}, "other edit")
    git_out(repo, "checkout", "-q", "main")
    commit_files(repo, {_OLD_PATH: _body("edited on main")}, "main edit")
    _merge(repo, "other")
    monkeypatch.chdir(repo)

    assert relocation.relocation_for(_OLD_PATH, _facts([_OLD_PATH])) is None


def test_an_unrelated_new_file_of_the_same_name_is_not_the_destination(
    tmp_path, monkeypatch
):
    """The basename narrows the search; the CONTENT decides. A branch that guts
    the old file and adds an unrelated namesake must not capture the decline."""
    repo = tmp_path / "repo"
    init_test_repo(repo)
    commit_files(repo, {_OLD_PATH: _body("base")}, "add the filter")
    git_out(repo, "checkout", "-q", "-b", "other")
    commit_files(repo, {_OLD_PATH: _body("edited on the other side")}, "other edit")
    git_out(repo, "checkout", "-q", "main")
    commit_files(
        repo,
        {_OLD_PATH: _LAUNCHER, _NEW_PATH: "# a different file that shares a name\n"},
        "gut the filter, add a namesake",
    )
    _merge(repo, "other")
    monkeypatch.chdir(repo)

    assert relocation.relocation_for(_OLD_PATH, _facts([_OLD_PATH])) is None


def _long_body(marker: str, count: int) -> str:
    """A body far longer than the sample cap, so WHERE the sample is taken from
    decides the verdict."""
    lines = [
        f"def handler_number_{n}(request, policy, upstream): pass" for n in range(count)
    ]
    lines.append(f"# {marker}")
    return "\n".join(lines) + "\n"


def test_a_candidate_holding_only_the_files_first_part_is_not_the_destination(
    tmp_path, monkeypatch
):
    """A file SPLIT in two: one new file takes the first chunk, the rest goes
    elsewhere. Sampling the base's first lines alone would see every one of them
    in that chunk and call it the destination, so the sample is spread across the
    whole body instead. 130 of 400 handlers is well under the match bar."""
    repo = tmp_path / "repo"
    init_test_repo(repo)
    commit_files(repo, {_OLD_PATH: _long_body("base", 400)}, "add the filter")
    git_out(repo, "checkout", "-q", "-b", "other")
    commit_files(repo, {_OLD_PATH: _long_body("edited elsewhere", 400)}, "other edit")
    git_out(repo, "checkout", "-q", "main")
    first_chunk = _long_body("base", 130)
    commit_files(
        repo, {_OLD_PATH: _LAUNCHER, _NEW_PATH: first_chunk}, "split off the first part"
    )
    _merge(repo, "other")
    monkeypatch.chdir(repo)

    assert relocation.relocation_for(_OLD_PATH, _facts([_OLD_PATH])) is None


def test_both_sides_relocating_is_not_a_one_sided_relocation(tmp_path, monkeypatch):
    """Neither side kept editing the old path, so there is no stranded side to
    name and the notice would tell one side to discard its own move."""
    repo = tmp_path / "repo"
    other_destination = "lib/egress/egress_filter.py"
    init_test_repo(repo)
    commit_files(repo, {_OLD_PATH: _body("base")}, "add the filter")
    git_out(repo, "checkout", "-q", "-b", "other")
    commit_files(
        repo,
        {_OLD_PATH: _LAUNCHER, other_destination: _body("base")},
        "move it somewhere else",
    )
    git_out(repo, "checkout", "-q", "main")
    commit_files(
        repo, {_OLD_PATH: _LAUNCHER + "# ours\n", _NEW_PATH: _body("base")}, "move it"
    )
    _merge(repo, "other")
    monkeypatch.chdir(repo)

    assert relocation.relocation_for(_OLD_PATH, _facts([_OLD_PATH])) is None


def test_two_candidates_carrying_the_body_name_neither(tmp_path, monkeypatch):
    """A real destination plus an archival copy give no evidence which one the
    launcher points at, and the wrong one sends the port into a dead file."""
    repo = tmp_path / "repo"
    archive = "pkg/src/egress_gateway/archived/egress_filter.py"
    init_test_repo(repo)
    commit_files(repo, {_OLD_PATH: _body("base")}, "add the filter")
    git_out(repo, "checkout", "-q", "-b", "other")
    commit_files(repo, {_OLD_PATH: _body("edited on the other side")}, "other edit")
    git_out(repo, "checkout", "-q", "main")
    commit_files(
        repo,
        {_OLD_PATH: _LAUNCHER, _NEW_PATH: _body("base"), archive: _body("base")},
        "move it, and keep a copy",
    )
    _merge(repo, "other")
    monkeypatch.chdir(repo)

    assert relocation.relocation_for(_OLD_PATH, _facts([_OLD_PATH])) is None


def test_a_stub_that_does_not_name_the_destination_is_not_a_relocation(
    tmp_path, monkeypatch
):
    """A launcher says where the body went. Content similarity alone cannot tell
    the real destination from a copy the stub never points at, and the port now
    ACTS on this answer — so the stub must name a directory of the candidate."""
    repo = tmp_path / "repo"
    unnamed = "unrelated/copies/egress_filter.py"
    init_test_repo(repo)
    commit_files(repo, {_OLD_PATH: _body("base")}, "add the filter")
    git_out(repo, "checkout", "-q", "-b", "other")
    commit_files(repo, {_OLD_PATH: _body("edited on the other side")}, "other edit")
    git_out(repo, "checkout", "-q", "main")
    commit_files(
        repo,
        {
            _OLD_PATH: '"""Gone."""\n\nraise SystemExit("moved")\n',
            unnamed: _body("base"),
        },
        "gut it, and stash the body somewhere it never names",
    )
    _merge(repo, "other")
    monkeypatch.chdir(repo)

    assert relocation.relocation_for(_OLD_PATH, _facts([_OLD_PATH])) is None


def test_the_launcher_is_what_creates_the_conflict(tmp_path, monkeypatch):
    """The same move with NO launcher left behind: git detects the rename,
    carries the other side's edit onto the new path, and nothing conflicts. The
    contrast that says the launcher, not the move, is the cause."""
    repo = tmp_path / "repo"
    init_test_repo(repo)
    commit_files(repo, {_OLD_PATH: _body("base")}, "add the filter")
    git_out(repo, "checkout", "-q", "-b", "other")
    commit_files(repo, {_OLD_PATH: _body("edited on the other side")}, "other edit")
    git_out(repo, "checkout", "-q", "main")
    (repo / _OLD_PATH).unlink()
    commit_files(repo, {_NEW_PATH: _body("base")}, "move with no launcher")
    _merge(repo, "other")
    monkeypatch.chdir(repo)

    assert git_out(repo, "diff", "--name-only", "--diff-filter=U") == ""
    assert "edited on the other side" in (repo / _NEW_PATH).read_text(encoding="utf-8")


def test_a_path_it_cannot_read_drops_that_path_and_not_the_run(tmp_path, monkeypatch):
    """A conflicted path whose bytes are not UTF-8 must not end the fan-out:
    run_git decodes strictly, and relocations() only enriches a prompt."""
    repo = tmp_path / "repo"
    binary = "assets/logo.bin"
    init_test_repo(repo)
    commit_files(repo, {_OLD_PATH: _body("base"), binary: "base\n"}, "add both")
    git_out(repo, "checkout", "-q", "-b", "other")
    commit_files(repo, {_OLD_PATH: _body("edited on the other side")}, "other edit")
    (repo / binary).write_bytes(b"\xff\xfe\x00other\xff")
    git_out(repo, "add", binary)
    commit_files(repo, {}, "other binary edit")
    git_out(repo, "checkout", "-q", "main")
    commit_files(
        repo, {_OLD_PATH: _LAUNCHER, _NEW_PATH: _body("base")}, "move into a package"
    )
    (repo / binary).write_bytes(b"\xfe\xff\x00main\xfe")
    git_out(repo, "add", binary)
    commit_files(repo, {}, "main binary edit")
    _merge(repo, "other")
    monkeypatch.chdir(repo)
    conflicted = git_out(repo, "diff", "--name-only", "--diff-filter=U").split("\n")
    assert binary in conflicted and _OLD_PATH in conflicted

    found = relocation.relocations(conflicted, set())

    assert binary not in found
    assert found[_OLD_PATH].destination == _NEW_PATH


def test_skipped_paths_are_never_judged(tmp_path, monkeypatch):
    """A modify/delete or sidecar path must not be forced into a whole-file
    shard by this: neither can act on the notice."""
    repo = _repo_with_the_move_on(tmp_path, "checked-out")
    monkeypatch.chdir(repo)

    assert relocation.relocations([_OLD_PATH], {_OLD_PATH}) == {}


def test_the_notice_tells_the_shard_to_keep_the_markers():
    """The decline is published by the marker sweep, so a notice that removed
    the markers would drop the stranded side silently."""
    moved = _moved(_OLD_PATH, _NEW_PATH)

    text = prompts.relocation_notice(moved)

    assert _NEW_PATH in text
    assert "LEAVE this file's conflict markers exactly as you found them." in text
    assert "Record a DECLINE" in text
    assert prompts.relocation_notice(None) == ""


def test_the_notice_reaches_the_shard_prompt():
    """A whole-file shard's prompt must carry it; every other shard must not."""
    moved = _moved(_OLD_PATH, _NEW_PATH)

    carried = prompts.shard_prompt("5289", _OLD_PATH, "/tmp/decline.json", "h", moved)

    assert _NEW_PATH in carried
    assert "RELOCATION" not in prompts.shard_prompt("5289", _OLD_PATH, "/d", "h")


def _text_relocation_repo(tmp_path: Path) -> Path:
    """A relocation in a file the block splitter CAN cut up.

    A Python relocation is one block spanning the module, which `_hunk_separable`
    already refuses, so `conflict_blocks` answers empty and the whole-file shard
    happens with or without the relocation arm. A text file splits into a block,
    so only that arm forces the whole-file shard here.
    """
    old, new_path = "docs/notes.txt", "pkg/docs/notes.txt"
    repo = tmp_path / "repo"

    def body(marker: str) -> str:
        lines = [
            f"a distinctive sentence number {n}, long enough to sample"
            for n in range(120)
        ]
        return "\n".join([*lines, f"# {marker}"]) + "\n"

    init_test_repo(repo)
    commit_files(repo, {old: body("base")}, "add the notes")
    git_out(repo, "checkout", "-q", "-b", "other")
    commit_files(repo, {old: body("edited on the other side")}, "other edit")
    git_out(repo, "checkout", "-q", "main")
    commit_files(
        repo,
        {old: f"see {new_path} for the real content now\n", new_path: body("base")},
        "move the notes",
    )
    _merge(repo, "other")
    return repo


def test_a_relocated_path_gets_one_whole_file_shard_carrying_the_notice(
    tmp_path, monkeypatch
):
    """The wiring, on a path the splitter would otherwise cut into blocks: a
    block shard gets `hunk_prompt`, which carries no notice, so the shard would
    merge the two texts instead of declining."""
    fanout = load_script(".github/resolver/auto-resolve/fanout.py")
    old, new_path = "docs/notes.txt", "pkg/docs/notes.txt"
    repo = _text_relocation_repo(tmp_path)
    monkeypatch.chdir(repo)
    assert len(fanout.conflict_blocks(old)) == 1, "the splitter must want to cut it"
    instance = fanout.Fanout()
    instance.files = [old]
    instance.pr_number = "5289"
    instance.dir = tmp_path / "logs"

    instance.plan_work()

    assert instance.relocated[old].destination == new_path
    assert instance.work == [fanout.Work(old, None)]
    assert new_path in instance.shard_prompt_for(0, instance.work[0])


def test_a_name_that_is_not_utf8_drops_the_run_to_no_relocations(tmp_path, monkeypatch):
    """`_added_paths` asks git for RAW path bytes, so a merge that ADDED a file
    whose NAME is not UTF-8 would end the fan-out before a shard starts — over a
    file no conflict names. The shared read is guarded like the per-path one."""
    bad_name = os.fsdecode(b"assets/na\xffme.bin")
    repo = tmp_path / "repo"
    init_test_repo(repo)
    commit_files(repo, {_OLD_PATH: _body("base")}, "add the filter")
    git_out(repo, "checkout", "-q", "-b", "other")
    commit_files(repo, {_OLD_PATH: _body("edited on the other side")}, "other edit")
    git_out(repo, "checkout", "-q", "main")
    (repo / "assets").mkdir()
    (repo / bad_name).write_bytes(b"x\n")
    commit_files(
        repo, {_OLD_PATH: _LAUNCHER, _NEW_PATH: _body("base")}, "move, and add a blob"
    )
    _merge(repo, "other")
    monkeypatch.chdir(repo)

    assert relocation.relocations([_OLD_PATH], set()) == {}


_POLICY = "sandbox/policy.py"
_GRANTS = "sandbox/grants.py"
_HEADER = ["import os", "import re", "import sys"]
_SECTION = [
    line
    for n in range(40)
    for line in (
        f"def grant_rule_number_{n}(request, scope):",
        f"    return permit_the_grant({n}, scope, request)",
    )
]
_TAIL = [f"def policy_check_number_{n}(document, host_entry):" for n in range(40)]


def _section_move_repo(tmp_path: Path, destination: bool) -> Path:
    """agent-glovebox #17456's shape: this PR moves a SECTION of policy.py into
    a differently named file policy.py imports, while the base edits two lines
    inside that section. With DESTINATION false the section is only deleted."""
    repo = tmp_path / "repo"
    edited = [
        line.replace("request)", "request, audit=True)") if n in (5, 31) else line
        for n, line in enumerate(_SECTION)
    ]
    init_test_repo(repo)
    commit_files(repo, {_POLICY: "\n".join(_HEADER + _SECTION + _TAIL) + "\n"}, "a")
    git_out(repo, "checkout", "-q", "-b", "other")
    commit_files(repo, {_POLICY: "\n".join(_HEADER + edited + _TAIL) + "\n"}, "b")
    git_out(repo, "checkout", "-q", "main")
    moved = {_POLICY: "\n".join([*_HEADER, "from sandbox.grants import *", *_TAIL])}
    if destination:
        moved[_GRANTS] = "\n".join(["import os", *_SECTION]) + "\n"
    commit_files(repo, moved, "move the grants out")
    _merge(repo, "other")
    return repo


def test_a_section_moved_to_an_imported_file_gets_the_edits_to_port(
    tmp_path, monkeypatch
):
    """The shard is told where the section went and handed the base's two-line
    edit, instead of comparing hundreds of lines by eye and giving up."""
    fanout = load_script(".github/resolver/auto-resolve/fanout.py")
    repo = _section_move_repo(tmp_path, destination=True)
    monkeypatch.chdir(repo)
    instance = fanout.Fanout()
    instance.files = [_POLICY]
    instance.writable = [_GRANTS]
    instance.pr_number = "17456"
    instance.dir = tmp_path / "logs"
    instance.dir.mkdir()

    instance.plan_work()

    moved = instance.relocated[_POLICY]
    assert (moved.destination, moved.span, moved.hunks) == (_GRANTS, (4, 83), 2)
    prompt = instance.shard_prompt_for(0, instance.work[0])
    assert "+    return permit_the_grant(15, scope, request, audit=True)" in prompt
    assert f"Make each edit above in `{_GRANTS}`" in prompt
    # The port stages a whole-file move's destination, so it must never see one.
    assert relocation.relocations([_POLICY], set()) == {}


def test_a_deleted_section_with_no_destination_declines_naming_it(
    tmp_path, monkeypatch
):
    """No added file carries the section, so the shard declines at once with a
    reason a human can act on: the deleted range and the edits it would drop."""
    repo = _section_move_repo(tmp_path, destination=False)
    monkeypatch.chdir(repo)

    found = relocation.relocations([_POLICY], set(), sections=True)[_POLICY]

    assert found.destination == ""
    text = prompts.relocation_notice(found, (_GRANTS,))
    assert "record a DECLINE" in text
    assert "deleted base lines 4-83" in text
    assert "edited them in 2 places" in text
