"""The merge-delta detector is what makes unattended conflict resolution safe.

A merge commit's tree is authored freely, so a resolution can introduce content
present in neither parent, and no ordinary one-parent diff shows it. These cases
drive real git repositories rather than stubbing git, because the whole question
is what `--remerge-diff` reports about real trees.

The two failure directions are not symmetric. A FALSE NEGATIVE — an invented
line the report omits — is the one that costs a merge, so the evil-merge case is
the load-bearing assertion here. A false positive only costs a human a read.
"""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(
        subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    / ".github"
    / "resolver"
    / "remerge-diff-report.py"
)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout


def commit(repo: Path, path: str, text: str, message: str) -> str:
    (repo / path).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@t")
    git(r, "config", "user.name", "t")
    return r


def report(repo: Path, base: str, head: str, **env: str) -> str:
    res = subprocess.run(
        ["python3", str(SCRIPT)],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "BASE_SHA": base,
            "HEAD_SHA": head,
            **env,
        },
    )
    return res.stdout


def _run_report(
    repo: Path, *args: str, base: str | None, head: str | None, **env: str
) -> subprocess.CompletedProcess[str]:
    """The full `CompletedProcess` for an invocation `report()` cannot express —
    `--commit`, `--shas-out` or `--settled-merges`, and a failure path whose
    stderr or exit status a test must read."""
    full_env = {"PATH": "/usr/bin:/bin:/usr/local/bin", **env}
    if base is not None:
        full_env["BASE_SHA"] = base
    if head is not None:
        full_env["HEAD_SHA"] = head
    return subprocess.run(
        ["python3", str(SCRIPT), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env=full_env,
    )


def _renderer():
    """`remerge-diff-report.py` itself, loaded as a module for its constants and
    its `_capture`/`_git` helpers — the properties a subprocess run cannot pin."""
    return _resolver_module("remerge-diff-report")


def conflicting_merge(
    repo: Path, ours: str, theirs: str, name: str = "f.txt"
) -> tuple[str, str]:
    """Build two branches that conflict on `name`, leaving the merge in
    progress. Returns (base_sha, merge_head_ref)."""
    base = commit(repo, name, "one\ntwo\nthree\n", "base")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, name, theirs, "side change")
    git(repo, "checkout", "-q", "main")
    commit(repo, name, ours, "main change")
    res = subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0, "fixture must actually conflict"
    return base, "side"


def test_an_invented_line_is_reported(repo: Path):
    # The resolution keeps both sides AND adds a line neither parent ever had.
    # This is the evil merge. Missing it is the failure that costs a merge.
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text(
        "one\nOURS\nTHEIRS\nINVENTED\nthree\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    out = report(repo, base, head)
    assert "INVENTED" in out, "the detector missed content present in neither parent"
    assert "Hand-authored merge-resolution deltas" in out


def test_an_ordinary_resolution_taking_both_sides_is_retired(repo: Path):
    # Both sides' own lines, nothing else. Every block traces to a parent, so
    # nothing needs a human — this is the false-positive direction.
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text("one\nOURS\nTHEIRS\nthree\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    assert report(repo, base, head).strip() == ""


def test_mechanical_merge_produces_no_report(repo: Path):
    # A merge git resolves on its own (disjoint files) never diverges from the
    # mechanical merge, so `--remerge-diff` names no delta path at all — a
    # different code path than a conflict resolution that traces down to empty.
    base = commit(repo, "f.txt", "one\n", "base")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "other.txt", "side\n", "side change")
    git(repo, "checkout", "-q", "main")
    commit(repo, "third.txt", "main\n", "main change")
    git(repo, "merge", "-q", "--no-edit", "side")
    head = git(repo, "rev-parse", "HEAD").strip()
    assert report(repo, base, head).strip() == ""


def test_no_merge_commits_produces_no_report(repo: Path):
    base = commit(repo, "f.txt", "one\n", "base")
    head = commit(repo, "f.txt", "two\n", "linear commit")
    assert report(repo, base, head).strip() == ""


def test_a_line_a_parent_added_ELSEWHERE_does_not_excuse_it_here(repo: Path):
    """The evil merge a whole-blob occurrence COUNT cannot see. `side` really
    did add `GUARD()` — at the far end of the file, for its own reasons. The
    resolution then inserts one at the conflict site, where nobody put it.
    Counting says a parent has more of these than the base did and retires the
    hunk; anchored, `side` never added it AFTER `one`, so it stays."""
    base = commit(repo, "f.txt", "one\ntwo\nthree\nfour\n", "base")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "f.txt", "one\nTHEIRS\nthree\nfour\nGUARD()\n", "side change")
    git(repo, "checkout", "-q", "main")
    commit(repo, "f.txt", "one\nOURS\nthree\nfour\n", "main change")
    res = subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0, "fixture must actually conflict"
    (repo / "f.txt").write_text(
        "one\nGUARD()\nOURS\nTHEIRS\nthree\nfour\nGUARD()\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    assert "GUARD()" in report(repo, base, head), (
        "a line a parent added somewhere else retired an insertion nobody made here"
    )


def test_a_derived_file_keeps_every_hunk_for_the_reviewer(repo: Path):
    # Tracing answers each hunk ALONE. For a file git must never line-merge
    # (`-merge`), hunks that each match a parent still combine into bytes no
    # generator produces — one side's entries beside the other's. The identical
    # resolution retires in `f.txt` above, so this pins the attribute, not the
    # content.
    commit(repo, ".gitattributes", "pnpm-lock.yaml -merge\n", "attrs")
    base, _ = conflicting_merge(
        repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n", name="pnpm-lock.yaml"
    )
    (repo / "pnpm-lock.yaml").write_text("one\nOURS\nTHEIRS\nthree\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    out = report(repo, base, head)
    assert "**Derived from the merged tree:**" in out, out
    assert "THEIRS" in out, "the delta must reach the reviewer"
    # The note that stands the reviewer down on content the head does not ship.
    # Its counts are the whole message, so they are asserted exactly.
    assert (
        "**Head carriage:** `pnpm-lock.yaml` — of the 1 block(s) this resolution "
        "added here the PR head carries 1, and of the 0 it removed the head "
        "still carries 0." in out
    ), out


def test_a_rule_declared_only_on_the_pr_side_is_still_derived(repo: Path):
    # The renderer runs from the base checkout and reads the PR head as git
    # objects, so a `-merge` rule the PR itself adds is absent from the working
    # tree's attributes. Reading them at the head too is what covers it.
    base, _ = conflicting_merge(
        repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n", name="pnpm-lock.yaml"
    )
    (repo / "pnpm-lock.yaml").write_text("one\nOURS\nTHEIRS\nthree\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    commit(repo, ".gitattributes", "pnpm-lock.yaml -merge\n", "attrs")
    head = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", base)  # the base checkout, without the rule

    out = report(repo, base, head)
    assert "**Derived from the merged tree:**" in out, out


def test_a_rule_declared_only_at_the_merge_is_still_derived(repo: Path):
    # A rule the resolution itself declares, and a later commit drops, sits in
    # NEITHER range endpoint — only the merge's own tree carries it.
    base, _ = conflicting_merge(
        repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n", name="pnpm-lock.yaml"
    )
    (repo / "pnpm-lock.yaml").write_text("one\nOURS\nTHEIRS\nthree\n", encoding="utf-8")
    (repo / ".gitattributes").write_text("pnpm-lock.yaml -merge\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    (repo / ".gitattributes").unlink()
    commit(repo, "f.txt", "unrelated\n", "drop the rule")
    head = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", base)  # the base checkout, without the rule

    out = report(repo, base, head)
    assert "**Derived from the merged tree:**" in out, out


def test_a_backtick_in_a_derived_path_cannot_close_its_code_span(repo: Path):
    # The note sits OUTSIDE the diff fence, where the reviewer trusts it, and
    # the path is PR-authored. A raw backtick would end the span and land the
    # rest of the name as live markdown.
    name = "we`ird-lock.yaml"
    commit(repo, ".gitattributes", f'"{name}" -merge\n', "attrs")
    base, _ = conflicting_merge(
        repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n", name=name
    )
    (repo / name).write_text("one\nOURS\nTHEIRS\nthree\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    out = report(repo, base, head)
    note = next(ln for ln in out.split("\n") if "Derived from the merged tree" in ln)
    assert "we'ird-lock.yaml" in note, note
    assert note.count("`") % 2 == 0, note


def test_fence_outruns_backtick_runs_in_the_diff(repo: Path):
    # The report's own fence must outrun any backtick run the diff's content
    # carries, or the diff closes it early and the rest of the report reads as
    # the diff's own text.
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text(
        "one\nOURS\nTHEIRS\n````\nfour backticks above\nthree\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    out = report(repo, base, head)
    fences = [ln for ln in out.split("\n") if ln.startswith("`````")]
    assert len(fences) == 2, out  # one opener, one closer, each 5+ backticks


def test_a_derived_file_whose_head_bytes_equal_a_parent_still_reports(repo: Path):
    # Supersession retires a file whose head bytes equal a parent's exactly.
    # For a derived file that is the failure itself: one side's manifest beside
    # the other side's lock, which no install reproduces. `-merge` leaves the
    # mechanical merge at OURS, so resolving to THEIRS is a real delta whose
    # head bytes are parent 2's.
    commit(repo, ".gitattributes", "pnpm-lock.yaml -merge\n", "attrs")
    base, _ = conflicting_merge(
        repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n", name="pnpm-lock.yaml"
    )
    (repo / "pnpm-lock.yaml").write_text("one\nTHEIRS\nthree\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    out = report(repo, base, head)
    assert "**Derived from the merged tree:**" in out, out
    assert "THEIRS" in out, "the delta must reach the reviewer"


def test_an_ordinary_file_beside_a_derived_one_still_retires(repo: Path):
    # The control: the attribute file is present and names another path, so a
    # regression that treats every path as derived is caught here rather than
    # reading as the rule working.
    commit(repo, ".gitattributes", "pnpm-lock.yaml -merge\n", "attrs")
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text("one\nOURS\nTHEIRS\nthree\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    assert report(repo, base, head).strip() == ""


def test_a_vendored_tree_file_is_derived_through_its_owning_prefix(repo: Path):
    # `-merge` on a whole DIRECTORY owns every file under it, so a file a later
    # change adds there is derived without being named. Nothing else pins the
    # directory-pattern form, and a slipped trailing slash would leave a whole
    # vendored tree retiring as traced.
    commit(repo, ".gitattributes", "vendor/** -merge\n", "attrs")
    (repo / "vendor" / "pkg").mkdir(parents=True)
    base, _ = conflicting_merge(
        repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n", name="vendor/pkg/mod.py"
    )
    (repo / "vendor" / "pkg" / "mod.py").write_text(
        "one\nOURS\nTHEIRS\nthree\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    out = report(repo, base, head)
    assert "**Derived from the merged tree:**" in out, out
    assert "THEIRS" in out, "the delta must reach the reviewer"


def _ratchet_ledger_merge(
    repo: Path, declare_attribute: bool = True
) -> tuple[str, str]:
    """A merge whose only delta is a ledger the caller marks with its OWN
    attribute rather than `-merge`. The resolution is one each parent wrote, so
    tracing retires it unless the file counts as derived."""
    if declare_attribute:
        commit(repo, ".gitattributes", "ledger.json ratchet-baseline\n", "attrs")
    base, _ = conflicting_merge(
        repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n", name="ledger.json"
    )
    (repo / "ledger.json").write_text("one\nOURS\nTHEIRS\nthree\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    return base, git(repo, "rev-parse", "HEAD").strip()


def test_a_caller_declared_attribute_makes_a_file_derived(repo: Path):
    # A ratchet baseline is fixed only by the merged tree, exactly as a `-merge`
    # lockfile is, but marking it `-merge` would also change how git merges it.
    # The caller names its own attribute instead.
    base, head = _ratchet_ledger_merge(repo)

    out = report(repo, base, head, AUTO_RESOLVE_DERIVED_ATTRS="ratchet-baseline")
    assert "**Derived from the merged tree:**" in out, out
    assert "THEIRS" in out, "the delta must reach the reviewer"


def test_a_valued_attribute_refuses_rather_than_dropping_the_file(repo: Path):
    # `ratchet-baseline=v2` answers with "v2", not "set". Reading that as "not a
    # member" would drop the ledger out of the derived set and retire its hunks
    # as traced — the review shrinking with nothing said, which is the direction
    # this whole seam must never fail in.
    commit(repo, ".gitattributes", "ledger.json ratchet-baseline=v2\n", "attrs")
    base, head = _ratchet_ledger_merge(repo, declare_attribute=False)

    res = subprocess.run(
        ["python3", str(SCRIPT)],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "BASE_SHA": base,
            "HEAD_SHA": head,
            "AUTO_RESOLVE_DERIVED_ATTRS": "ratchet-baseline",
        },
    )
    assert res.returncode != 0, res.stdout
    assert "carries a VALUE" in res.stderr, res.stderr


def test_an_undeclared_attribute_leaves_the_file_ordinary(repo: Path):
    # The control, and the proof the assertion above is not vacuous: the same
    # tree with the attribute UNDECLARED retires the same hunk as traced.
    base, head = _ratchet_ledger_merge(repo)

    assert report(repo, base, head).strip() == ""


def _rule_table(tmp_path: Path, owned: str, rederived: str) -> str:
    """A stand-in caller rule table answering only the ownership queries. Any
    `--root=` run exits 1, so a path this table retires without re-derivation
    would come BACK as a kept hunk if the renderer regenerated after all."""
    mjs = tmp_path / "rules.mjs"
    mjs.write_text(
        "const a = process.argv.slice(2);\n"
        'if (a.includes("--owned")) {\n'
        f'  const out = a.includes("--rederived-only") ? {rederived!r} : {owned!r};\n'
        "  if (out) console.log(out);\n"
        "  process.exit(0);\n"
        "}\n"
        "process.exit(1);\n",
        encoding="utf-8",
    )
    return str(mjs)


def _derived_conflict_beside_a_source_edit(repo: Path) -> tuple[str, str]:
    """A merge that conflicts on a `-merge` file `gen.lock` (resolved to bytes
    neither parent holds, as a regeneration produces) AND on `f.txt` (resolved
    with an invented line). Returns (base_sha, head_sha)."""
    commit(repo, ".gitattributes", "gen.lock -merge\n", "attrs")
    commit(repo, "gen.lock", "g-one\ng-two\n", "gen base")
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text("one\nOURS\nTHEIRS\nINVENTED\nthree\n", "utf-8")
    (repo / "gen.lock").write_text("g-one\nGENERATED-JUNK\n", "utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    return base, git(repo, "rev-parse", "HEAD").strip()


def test_a_derived_file_a_check_rederives_retires_whole(repo: Path, tmp_path: Path):
    # `-merge` only says no PARENT'S bytes can vouch for the file; a required
    # check re-deriving it from source judges the merged tree itself, which is
    # the whole-file answer the derived note asks for. The source hunk beside
    # it must still reach the reviewer.
    base, head = _derived_conflict_beside_a_source_edit(repo)
    table = _rule_table(tmp_path, owned="gen.lock", rederived="gen.lock")

    out = report(
        repo,
        base,
        head,
        AUTO_RESOLVE_RESOLVER_MJS=table,
        PATH=os.environ["PATH"],
    )
    assert "**Generator-owned:**" in out, out
    assert "GENERATED-JUNK" not in out, "a check-rederived delta reached the reviewer"
    assert "**Derived from the merged tree:**" not in out, out
    assert "INVENTED" in out, "the source hunk beside it must still be read"


def test_an_all_generated_resolution_renders_nothing(repo: Path, tmp_path: Path):
    # The resolve job's self-review reads a non-empty report as "something to
    # review" and spends a model run on it, so a resolution made ONLY of
    # check-rederived files must render nothing at all.
    commit(repo, ".gitattributes", "gen.lock -merge\n", "attrs")
    base, _ = conflicting_merge(
        repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n", name="gen.lock"
    )
    (repo / "gen.lock").write_text("one\nGENERATED-JUNK\nthree\n", "utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()
    table = _rule_table(tmp_path, owned="gen.lock", rederived="gen.lock")

    out = report(
        repo,
        base,
        head,
        AUTO_RESOLVE_RESOLVER_MJS=table,
        PATH=os.environ["PATH"],
    )
    assert out.strip() == "", out


def test_a_pre_pass_verified_lockfile_retires_without_rederiving(
    repo: Path, tmp_path: Path
):
    # No check re-derives a lockfile, so it normally needs the scratch-worktree
    # regeneration. AUTO_RESOLVE_PRE_PASS_VERIFIED says bundle.py's own
    # `--verify` post-condition already compared these bytes in this job; the
    # rule table here fails any `--root=` run, so a kept GENERATED-JUNK hunk
    # would prove the renderer regenerated after all.
    base, head = _derived_conflict_beside_a_source_edit(repo)
    table = _rule_table(tmp_path, owned="gen.lock", rederived="")

    out = report(
        repo,
        base,
        head,
        AUTO_RESOLVE_RESOLVER_MJS=table,
        AUTO_RESOLVE_VERIFY_REGENERATED="true",
        AUTO_RESOLVE_PRE_PASS_VERIFIED="true",
        PATH=os.environ["PATH"],
    )
    assert "**Regenerated (verified):**" in out, out
    assert "GENERATED-JUNK" not in out, "an unrederived lockfile delta was kept"
    assert "INVENTED" in out, "the source hunk beside it must still be read"
    # `**Head carriage:**` says the retiring note above claims the delta does
    # not SHIP. This note claims a check re-derived the bytes, which is a
    # different claim, so the counts would describe it wrongly.
    assert "**Head carriage:** `gen.lock`" not in out, out


def test_a_lockfile_without_the_pre_pass_flag_stays_in_the_review(
    repo: Path, tmp_path: Path
):
    # The fail-toward-review direction the pre-pass flag rests on: nothing has
    # compared these bytes (this table fails every `--root=` run), so the delta
    # is kept rather than retired on a claim nobody made.
    base, head = _derived_conflict_beside_a_source_edit(repo)
    table = _rule_table(tmp_path, owned="gen.lock", rederived="")

    out = report(
        repo,
        base,
        head,
        AUTO_RESOLVE_RESOLVER_MJS=table,
        AUTO_RESOLVE_VERIFY_REGENERATED="true",
        PATH=os.environ["PATH"],
    )
    assert "**Regenerated (verified):**" not in out, out
    assert "GENERATED-JUNK" in out, "an unverified lockfile delta was retired"
    assert "**Regenerated output does NOT match:**" not in out, (
        "a derived path must not carry the hunk-read note beside the whole-file one"
    )


def test_a_resolution_corrected_by_a_later_commit_is_retired(repo: Path):
    # A pushed merge's remerge-diff never changes, so a follow-up commit is the
    # only correction available. Without this the corrected resolution could
    # never clear, and the report would nag forever.
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text(
        "one\nOURS\nTHEIRS\nINVENTED\nthree\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    merge = git(repo, "rev-parse", "HEAD").strip()

    flagged = report(repo, base, merge)
    assert "INVENTED" in flagged, "precondition: it must be flagged before the fix"

    commit(repo, "f.txt", "one\nOURS\nTHEIRS\nthree\n", "drop the invented line")
    head = git(repo, "rev-parse", "HEAD").strip()
    assert report(repo, base, head).strip() == ""


def test_a_retired_path_git_had_to_ESCAPE_keeps_its_carriage_evidence(repo: Path):
    """Git quotes a `diff --git` header for a path holding a backslash, so that
    section matches none of the raw paths `--name-only -z` reported. Resolving
    it back to the raw path is what keeps the retired section's head counts,
    which are the evidence a reviewer needs to stand down."""
    weird = "we\\ird.txt"
    base = commit(repo, "f.txt", "one\ntwo\nthree\n", "base f")
    commit(repo, weird, "one\ntwo\nthree\n", "base weird")
    git(repo, "checkout", "-q", "-b", "side")
    for name in ("f.txt", weird):
        (repo / name).write_text("one\nTHEIRS\nthree\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "side change")
    git(repo, "checkout", "-q", "main")
    for name in ("f.txt", weird):
        (repo / name).write_text("one\nOURS\nthree\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "main change")
    res = subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0, "fixture must actually conflict"
    (repo / "f.txt").write_text("one\nOURS\nTHEIRS\nINVENTED\nthree\n", "utf-8")
    (repo / weird).write_text("one\nOURS\nTHEIRS\nSMUGGLED\nthree\n", "utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    # A later commit puts the escaped file back to one parent's bytes, which is
    # what retires it. `f.txt` keeps the section the report is rendered for.
    commit(repo, weird, "one\nOURS\nthree\n", "undo the weird file's resolution")
    head = git(repo, "rev-parse", "HEAD").strip()

    out = report(repo, base, head)
    assert "INVENTED" in out, out
    assert "SMUGGLED" not in out, "the retired file's hunk must not be in the fence"
    assert f"**Head carriage:** `{weird}`" in out, out


def test_a_PARTLY_undone_resolution_stays_in_the_report(repo: Path):
    # `_line_runs` joins consecutive added lines into ONE block, so a comment
    # above a smuggled line is a single unit. A later commit that merely rewords
    # the comment drops the block's count to zero while the smuggled line still
    # ships, and the still-shipping delta would leave the report unread.
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text(
        "one\nOURS\nTHEIRS\n# why we do this\nDANGEROUS=1\nthree\n",
        encoding="utf-8",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    merge = git(repo, "rev-parse", "HEAD").strip()
    assert "DANGEROUS" in report(repo, base, merge), (
        "precondition: flagged at the merge"
    )

    commit(
        repo,
        "f.txt",
        "one\nOURS\nTHEIRS\n# reworded rationale\nDANGEROUS=1\nthree\n",
        "reword only the comment",
    )
    head = git(repo, "rev-parse", "HEAD").strip()
    assert "DANGEROUS" in report(repo, base, head)


@pytest.mark.parametrize(
    ("base", "parent", "retired"),
    [
        ("A\nX\nY\n", "X\nY\nA\nGUARD\n", False),
        ("A\nX\nY\n", "A\nGUARD\nX\nY\n", True),
        ("P\nA\nX\nY\n", "X\nY\nP\nA\nGUARD\n", False),
        ("P\nA\nX\nY\n", "P\nA\nGUARD\nX\nY\n", True),
    ],
    ids=[
        "parent moved the anchor",
        "anchor stayed put",
        "parent moved the anchor WITH its predecessor",
        "anchor stayed put, with a predecessor",
    ],
)
def test_an_anchor_a_parent_MOVED_does_not_retire_the_hunk(
    base: str, parent: str, retired: bool
) -> None:
    """Counts cannot tell an anchor that stayed and gained a line from one the
    parent moved and gained a line at its new home: every count is 1 either way,
    and retiring the moved case clears an insertion the parent made somewhere
    else. The predecessor cases pin what the preceding line alone cannot see —
    `P` precedes `A` on both sides, so only `X` and `Y` crossing the anchor
    names the move."""
    m = _novelty()
    blobs = m.ParentBlobs(base=base, parent1=parent, parent2=base)
    hunk = "@@ -1,3 +1,4 @@\n A\n+GUARD\n X\n"
    assert m.hunk_traced_to_the_parents(hunk, blobs) is retired


def test_a_deletion_the_resolution_made_alone_is_reported(repo: Path):
    # The directional half of the trace: a line BOTH parents still carry, which
    # the resolution dropped. Base count is not greater than the parents', so it
    # must stay under review. This is a guardrail silently removed via a merge.
    base = commit(repo, "f.txt", "keep\nGUARD\ntail\n", "base")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "f.txt", "keep\nGUARD\ntail\nside\n", "side appends")
    git(repo, "checkout", "-q", "main")
    commit(repo, "f.txt", "keep\nGUARD\ntail\nmain\n", "main appends")
    res = subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    # Resolve, but silently drop GUARD — which neither side touched.
    (repo / "f.txt").write_text("keep\ntail\nside\nmain\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    out = report(repo, base, head)
    assert "GUARD" in out, "a line neither parent removed was dropped and not reported"


def test_the_provenance_block_names_both_sides(repo: Path):
    # The downstream reviewer has no shell and cannot read the parents, so
    # without this block a deliberate removal and a dropped line are identical.
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text(
        "one\nOURS\nTHEIRS\nINVENTED\nthree\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    out = report(repo, base, head)
    assert "Which side changed each file" in out
    assert "parent 1:" in out and "parent 2:" in out
    assert "main change" in out and "side change" in out


def test_shas_out_lists_only_the_merges_that_survived(repo: Path, tmp_path: Path):
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text(
        "one\nOURS\nTHEIRS\nINVENTED\nthree\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    out_file = tmp_path / "shas.txt"
    subprocess.run(
        ["python3", str(SCRIPT), "--shas-out", str(out_file)],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "BASE_SHA": base,
            "HEAD_SHA": head,
        },
    )
    assert out_file.read_text(encoding="utf-8").split() == [head]


def test_shas_out_is_emptied_when_there_is_nothing_to_review(
    repo: Path, tmp_path: Path
):
    # A mechanical merge renders no report at all. The list must be written
    # EMPTY rather than left holding an earlier head's shas, which would
    # suppress a finding about a merge the current head no longer carries.
    out = tmp_path / "shas.txt"
    out.write_text("staleshafromanearlierhead\n", encoding="utf-8")
    base = commit(repo, "f.txt", "one\n", "base")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "other.txt", "side\n", "side change")
    git(repo, "checkout", "-q", "main")
    commit(repo, "third.txt", "main\n", "main change")
    git(repo, "merge", "-q", "--no-edit", "side")
    head = git(repo, "rev-parse", "HEAD").strip()

    res = _run_report(repo, "--shas-out", str(out), base=base, head=head)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == ""
    assert out.read_text(encoding="utf-8") == ""


def _two_conflicting_merges(repo: Path) -> tuple[str, str, str]:
    """Base, and two conflicted merges in sequence on one branch, each with its
    own resolution delta."""
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text(
        "one\nOURS\nTHEIRS\nFIRST-DELTA\nthree\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    first = git(repo, "rev-parse", "HEAD").strip()

    git(repo, "checkout", "-q", "-b", "side2")
    commit(repo, "f.txt", "one\nOURS\nTHEIRS\nFIRST-DELTA\nthree\nTHEIRS2\n", "side2")
    git(repo, "checkout", "-q", "main")
    commit(repo, "f.txt", "one\nOURS\nTHEIRS\nFIRST-DELTA\nthree\nOURS2\n", "main2")
    subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side2"],
        capture_output=True,
        text=True,
        check=False,
    )
    (repo / "f.txt").write_text(
        "one\nOURS\nTHEIRS\nFIRST-DELTA\nthree\nOURS2\nTHEIRS2\nSECOND-DELTA\n",
        encoding="utf-8",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    return base, first, git(repo, "rev-parse", "HEAD").strip()


def test_two_merges_report_in_chronological_order(repo: Path):
    # Two conflicted merges on one branch: both sections appear, oldest first.
    base, first, head = _two_conflicting_merges(repo)
    out = report(repo, base, head)
    assert "FIRST-DELTA" in out and "SECOND-DELTA" in out
    assert out.index(first[:12]) < out.index(head[:12])


def test_an_unreadable_settled_list_hides_no_merge_from_the_reviewer(
    repo: Path, tmp_path: Path
):
    # The filter fails toward REVIEW: a settled list that never arrived — a
    # failed read, a step that did not run — must leave every merge in front of
    # the reviewer, never quietly retire one nobody read.
    base, _first, head = _two_conflicting_merges(repo)
    res = _run_report(
        repo,
        "--settled-merges",
        str(tmp_path / "never-written.txt"),
        base=base,
        head=head,
    )
    assert res.returncode == 0, res.stderr
    assert "FIRST-DELTA" in res.stdout and "SECOND-DELTA" in res.stdout


def test_section_is_collapsed_with_the_sha_visible_in_the_summary(repo: Path):
    # Long deltas are collapsed so a multi-merge report doesn't dominate the PR
    # page; the sha stays in the always-visible <summary> so it's still scannable.
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text(
        "one\nOURS\nTHEIRS\nINVENTED\nthree\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    out = report(repo, base, head)
    assert out.count("<details>") == 1 and out.count("</details>") == 1
    summary = out.split("<summary>", 1)[1].split("</summary>", 1)[0]
    assert head[:12] in summary  # scannable while collapsed
    assert "INVENTED" not in summary  # the diff body is inside, not the summary


def test_commit_mode_refuses_a_commit_that_is_not_a_merge(repo: Path):
    # --remerge-diff on an ordinary commit prints its ordinary diff, which this
    # report's framing would present as a hand-authored resolution.
    head = commit(repo, "f.txt", "one\n", "linear commit")
    res = _run_report(repo, "--commit", head, base=None, head=None)
    assert res.returncode != 0
    assert "not a merge commit" in res.stderr


def test_commit_mode_emits_a_section_the_size_cap_would_have_dropped(repo: Path):
    # One merge has nothing to trade against the cap: dropping it would leave a
    # report whose only content is the notice that it has no content, and a
    # reviewer that (correctly) refuses to clear a delta it never saw.
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text(
        "one\nOURS\nTHEIRS\n" + "PADDING\n" * 200, encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    res = _run_report(
        repo, "--commit", head, base=None, head=None, REMERGE_REPORT_MAX_BYTES="600"
    )
    assert res.returncode == 0, res.stderr
    assert "PADDING" in res.stdout
    assert _renderer().OMITTED_NOTICE not in res.stdout


def test_commit_mode_shows_a_resolution_that_is_no_parents_bytes(repo: Path):
    # In --commit mode the commit under review is the only revision there is, so
    # SUPERSESSION must not run at all: comparing the resolution against the
    # merge's OWN tree would mark every delta superseded and empty the report.
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text("one\nOURS\nINVENTED\nthree\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    res = _run_report(repo, "--commit", head, base=None, head=None)
    assert res.returncode == 0, res.stderr
    assert "**Superseded at head:**" not in res.stdout
    assert "INVENTED" in res.stdout
    assert "THEIRS" in res.stdout  # the side the resolution dropped


def _two_sided_conflict(repo: Path, resolution: str, name: str = "s.sh") -> str:
    """A conflict where one side DELETES a line the base had and the other
    CHANGES the adjacent one, so git merges both edits into a single conflict
    region. Resolving it needs one block from each side. Returns the merge sha."""
    commit(repo, name, "one\ntwo\nthree\n", f"chore: add {name}")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, name, "one\nthree\n", "refactor: drop two")
    git(repo, "checkout", "-q", "main")
    commit(repo, name, "one\ntwo\nTHREE\n", "feat: main shouts three")
    subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        text=True,
        check=False,
    )
    (repo / name).write_text(resolution, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    return git(repo, "rev-parse", "HEAD").strip()


def _lines(edits: dict[str, tuple[int, str]]) -> str:
    """Nine numbered lines, with each EDITS entry's line replaced."""
    lines = [f"line{i}" for i in range(9)]
    for index, text in edits.values():
        lines[index] = text
    return "".join(f"{line}\n" for line in lines)


def _octopus(
    repo: Path, edits: dict[str, tuple[int, str]], resolution: str | None = None
) -> tuple[str, str]:
    """An octopus of main and one branch per EDITS entry, each branch replacing
    one line of f.txt. With RESOLUTION, the merge is committed by hand with that
    f.txt, since `git merge` refuses parents that conflict. Returns (base, merge)."""
    base = commit(repo, "f.txt", _lines({}), "base")
    for name, edit in edits.items():
        git(repo, "checkout", "-q", "-b", name, base)
        commit(repo, "f.txt", _lines({name: edit}), f"{name} edits f.txt")
    git(repo, "checkout", "-q", "main")
    # main needs a commit of its own, or `git merge` fast-forwards to the first
    # branch and lands one parent fewer.
    commit(repo, "main.txt", "main\n", "main file")
    if resolution is None:
        git(repo, "merge", "--no-edit", "-q", *edits)
    else:
        (repo / "f.txt").write_text(resolution, encoding="utf-8")
        git(repo, "add", "-A")
        parents = [arg for name in ["main", *edits] for arg in ("-p", name)]
        tree = git(repo, "write-tree").strip()
        merge = git(repo, "commit-tree", tree, *parents, "-m", "octopus").strip()
        git(repo, "reset", "-q", "--hard", merge)
    head = git(repo, "rev-parse", "HEAD").strip()
    assert (
        len(git(repo, "rev-list", "--parents", "-n1", head).split()) == len(edits) + 2
    )
    return base, head


_THREE_SIDES = {"a": (1, "A"), "b": (4, "B"), "c": (7, "C")}


def test_a_clean_octopus_reports_nothing(repo: Path):
    # git's own octopus strategy wrote this tree, so the fold reconstructs it
    # exactly and no line is hand-authored.
    base, head = _octopus(repo, _THREE_SIDES)
    assert (repo / "f.txt").read_text(encoding="utf-8") == _lines(_THREE_SIDES)
    assert report(repo, base, head) == ""


def test_an_octopus_hand_edit_is_reported(repo: Path):
    base, head = _octopus(
        repo, _THREE_SIDES, resolution=_lines(_THREE_SIDES) + "INVENTED\n"
    )
    out = report(repo, base, head)
    assert "+INVENTED" in out
    # Each parent's own edit is mechanical, so none reads as hand-authored.
    for _index, text in _THREE_SIDES.values():
        assert f"\n+{text}\n" not in out
    for parent in ("parent 1:", "parent 4:"):
        assert parent in out


def test_an_octopus_whose_parents_conflict_is_reported(repo: Path):
    # git's octopus strategy refuses parents that conflict, so a person wrote
    # this one. Its resolution takes branch a's line whole, which is a parent's
    # bytes, yet the report must still name the conflict rather than pass.
    sides = {"a": (1, "A"), "b": (1, "B"), "c": (7, "C")}
    base, head = _octopus(
        repo, sides, resolution=_lines({"a": sides["a"], "c": sides["c"]})
    )
    out = report(repo, base, head)
    assert "CONFLICT (content): Merge conflict in f.txt" in out
    assert head[:12] in out


def test_the_cap_is_off_unless_asked_for(repo: Path):
    # The readers that audit have no size limit; only the PR comment does. A
    # merge dropped from what they read is a merge nobody looks at.
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text(
        "one\nOURS\nTHEIRS\nINVENTED\nthree\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    assert "INVENTED" in report(repo, base, head)
    capped = report(repo, base, head, REMERGE_REPORT_MAX_BYTES="200")
    assert "INVENTED" not in capped and "omitted" in capped


# ── the retirement predicates, driven directly ───────────────────────────────
# `.github/resolver/_merge_delta_novelty.py` holds the predicates the renderer
# above calls. The `report()` cases reach them through a real merge; these reach
# them with the three reference texts spelled out, which is the only way to pin
# a case a git merge cannot be made to produce.
def _resolver_module(name: str):
    """`.github/resolver/NAME.py` loaded as a module."""
    spec = importlib.util.spec_from_file_location(name, SCRIPT.parent / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _novelty():
    return _resolver_module("_merge_delta_novelty")


def _lockentries():
    return _resolver_module("_shared_lock_entries")


def _notes():
    """`_merge_delta_notes` imports its siblings by bare name, so its own
    directory has to be importable while it loads."""
    sys.path.insert(0, str(SCRIPT.parent))
    try:
        return _resolver_module("_merge_delta_notes")
    finally:
        sys.path.remove(str(SCRIPT.parent))


_HUNK = "@@ -1,3 +1,4 @@\n one\n+GUARD()\n two\n three\n"


def test_bundle_novelty_refuses_a_line_a_parent_added_elsewhere():
    m = _novelty()
    blobs = m.ParentBlobs(
        base="one\ntwo\nthree\n",
        # The parent really did add GUARD() — at the far end, not after `one`.
        parent1="one\ntwo\nthree\nGUARD()\n",
        parent2="one\ntwo\nthree\n",
    )
    assert m.hunk_traced_to_the_parents(_HUNK, blobs) is False


def test_bundle_novelty_still_retires_the_same_addition_made_here():
    m = _novelty()
    blobs = m.ParentBlobs(
        base="one\ntwo\nthree\n",
        parent1="one\nGUARD()\ntwo\nthree\n",
        parent2="one\ntwo\nthree\n",
    )
    assert m.hunk_traced_to_the_parents(_HUNK, blobs) is True


def test_bundle_novelty_refuses_an_anchor_a_parent_created_by_deleting():
    """An anchor is not proof of an addition: a parent that merely DROPPED the
    line between `A` and `GUARD` makes them newly adjacent, so an anchored count
    alone would clear a second `GUARD` nobody added. The bare run answers "a
    parent added this text at all" and refuses it."""
    m = _novelty()
    hunk = "@@ -1,2 +1,3 @@\n A\n+GUARD\n GUARD\n"
    blobs = m.ParentBlobs(
        base="A\nOLD\nGUARD\n",
        parent1="A\nGUARD\n",
        parent2="A\nOLD\nGUARD\n",
    )
    assert m.hunk_traced_to_the_parents(hunk, blobs) is False


_REMOVAL_HUNK = "@@ -1,4 +1,3 @@\n one\n-GUARD()\n two\n three\n"


def test_bundle_novelty_refuses_a_line_a_parent_deleted_elsewhere():
    """The removal half of the same question. Unanchored, base holding two
    `GUARD()` against a parent holding one retires the hunk on a count alone —
    even though the copy the parent dropped is not the copy the resolution did."""
    m = _novelty()
    blobs = m.ParentBlobs(
        base="one\nGUARD()\ntwo\nthree\nGUARD()\n",
        parent1="one\nGUARD()\ntwo\nthree\n",
        parent2="one\nGUARD()\ntwo\nthree\nGUARD()\n",
    )
    assert m.hunk_traced_to_the_parents(_REMOVAL_HUNK, blobs) is False


def test_bundle_novelty_refuses_a_split_parent_trace():
    """Both halves must come from ONE parent. Parent 1 adds the text elsewhere
    and parent 2 merely deletes the line between the anchor and it, so each
    answers one half and neither wrote the insertion."""
    m = _novelty()
    hunk = "@@ -1,2 +1,3 @@\n A\n+GUARD\n GUARD\n"
    blobs = m.ParentBlobs(
        base="A\nOLD\nGUARD\n",
        parent1="A\nOLD\nGUARD\nGUARD\n",
        parent2="A\nGUARD\n",
    )
    assert m.hunk_traced_to_the_parents(hunk, blobs) is False


def test_bundle_novelty_refuses_a_run_with_no_anchor():
    """A run opening the hunk has no neighbour to anchor to, and a bare block is
    the location-agnostic comparison the anchor replaces — so it never traces."""
    m = _novelty()
    hunk = "@@ -0,0 +1,2 @@\n+GUARD()\n one\n"
    blobs = m.ParentBlobs(base="one\n", parent1="one\nGUARD()\n", parent2="one\n")
    assert m.hunk_traced_to_the_parents(hunk, blobs) is False


def test_bundle_novelty_never_joins_a_run_across_a_conflict_marker():
    """A marker BREAKS a run. Spliced, `A1` + `B1` becomes one block that traces
    to a parent holding both, retiring a hunk neither run traces on its own."""
    m = _novelty()
    hunk = "@@ -1,2 +1,5 @@\n one\n+A1\n+<<<<<<< HEAD\n+B1\n two\n"
    blobs = m.ParentBlobs(
        base="one\ntwo\n", parent1="one\nA1\nB1\ntwo\n", parent2="one\ntwo\n"
    )
    assert m.hunk_traced_to_the_parents(hunk, blobs) is False


def test_bundle_novelty_refuses_two_unrelated_edits_by_one_parent():
    """One parent can raise both counts through two edits at different sites:
    an appended `GUARD` raises the bare count while deleting `OLD` raises the
    anchored one. Requiring exactly one occurrence names a single site."""
    m = _novelty()
    hunk = "@@ -1,2 +1,3 @@\n A\n+GUARD\n GUARD\n"
    blobs = m.ParentBlobs(
        base="A\nOLD\nGUARD\nX\n",
        parent1="A\nGUARD\nX\nGUARD\n",
        parent2="A\nOLD\nGUARD\nX\n",
    )
    assert m.hunk_traced_to_the_parents(hunk, blobs) is False


def test_bundle_novelty_refuses_an_ambiguous_anchor_line():
    """A repeated anchor names no site. The parent added `GUARD` after the
    SECOND `A` and the resolution added it after the FIRST, yet both the run and
    its anchored form occur exactly once — only the anchor LINE's own count
    separates them."""
    m = _novelty()
    hunk = "@@ -1,4 +1,5 @@\n A\n+GUARD\n X\n A\n Y\n"
    blobs = m.ParentBlobs(
        base="A\nX\nA\nY\n",
        parent1="A\nX\nA\nGUARD\nY\n",
        parent2="A\nX\nA\nY\n",
    )
    assert m.hunk_traced_to_the_parents(hunk, blobs) is False


def test_bundle_novelty_refuses_an_anchor_made_unique_by_a_deletion():
    """A parent can make its own anchor unique by deleting the other copy. Base
    `A / X / A / Y`, a parent that drops the FIRST `A` and adds `GUARD` after the
    survivor, a resolution that adds `GUARD` after the first: the parent holds
    one `A`, so an anchor counted on the parent alone names a site the
    resolution never touched."""
    m = _novelty()
    hunk = "@@ -1,4 +1,5 @@\n A\n+GUARD\n X\n A\n Y\n"
    blobs = m.ParentBlobs(
        base="A\nX\nA\nY\n",
        parent1="X\nA\nGUARD\nY\n",
        parent2="A\nX\nA\nY\n",
    )
    assert m.hunk_traced_to_the_parents(hunk, blobs) is False


def test_bundle_novelty_retires_a_run_a_parent_added_with_its_own_anchor():
    """The other side of that rule: an anchor absent from the base came WITH the
    run, so no earlier occurrence competes with it and the site is identified."""
    m = _novelty()
    hunk = "@@ -1,2 +1,3 @@\n NEW\n+GUARD\n Y\n"
    blobs = m.ParentBlobs(
        base="Y\n",
        parent1="NEW\nGUARD\nY\n",
        parent2="Y\n",
    )
    assert m.hunk_traced_to_the_parents(hunk, blobs) is True


_CONFLICT_HUNK = (
    "@@ -1,7 +1,2 @@\n one\n-<<<<<<< a (drop two)\n-three\n-=======\n"
    "-two\n THREE\n->>>>>>> b (shout three)\n"
)


def test_bundle_novelty_retires_a_side_git_itself_delimited():
    """Inside a conflict every run is marker-adjacent, so no anchor exists and
    demanding one refuses the whole population this instrument reads. Git chose
    the position there; the resolution chose only which side to keep."""
    m = _novelty()
    blobs = m.ParentBlobs(
        base="one\ntwo\nthree\n", parent1="one\nthree\n", parent2="one\ntwo\nTHREE\n"
    )
    assert m.hunk_traced_to_the_parents(_CONFLICT_HUNK, blobs) is True


def test_bundle_novelty_refuses_a_conflict_side_NEITHER_parent_wrote():
    """The fail-closed direction inside a conflict: dropping the anchor there
    must not drop the parent comparison with it."""
    m = _novelty()
    invented = _CONFLICT_HUNK.replace("-three\n", "-INVENTED\n")
    blobs = m.ParentBlobs(
        base="one\ntwo\nthree\n", parent1="one\nthree\n", parent2="one\ntwo\nTHREE\n"
    )
    assert m.hunk_traced_to_the_parents(invented, blobs) is False


def test_bundle_novelty_refuses_an_anchor_BOTH_parents_introduced() -> None:
    """An anchor absent from the base is not automatically this parent's: with
    base `X / M / Y / N`, parent 1 adding `A / GUARD` after `X` and parent 2
    adding `A` after `Y`, a resolution adding `GUARD` after parent 2's `A`
    matches parent 1's block at a site parent 1 never touched."""
    m = _novelty()
    hunk = "@@ -1,4 +1,5 @@\n A\n+GUARD\n N\n"
    blobs = m.ParentBlobs(
        base="X\nM\nY\nN\n",
        parent1="X\nA\nGUARD\nM\nY\nN\n",
        parent2="X\nM\nY\nA\nN\n",
    )
    assert m.hunk_traced_to_the_parents(hunk, blobs) is False


# ── what the head still carries ──────────────────────────────────────────────
# A count handed to the reviewer when a file drops out of the fence, so no
# inference has to fill that gap.


def test_head_carriage_counts_whole_blocks_and_never_a_marker():
    """Blocks, not lines, and a conflict marker is in none of them.

    Counting a marker into a block would make it match no revision of any file,
    so a run the head really carries would report as gone — and it is this
    note's TRUE answer that stands a reviewer down.
    """
    m = _novelty()
    hunk = "@@ -1,3 +1,3 @@\n one\n-GONE\n+KEPT\n two\n"
    head = "one\nKEPT\ntwo\n"

    assert m.blocks_carried_at_head(hunk, "+", head) == (1, 1)
    assert m.blocks_carried_at_head(hunk, "-", head) == (0, 1)
    marked = "@@ -1,3 +1,2 @@\n one\n-<<<<<<< HEAD\n-KEPT\n two\n"
    assert m.blocks_carried_at_head(marked, "-", head) == (1, 1)
    blank = "@@ -1,2 +1,3 @@\n one\n+\n two\n"
    assert m.blocks_carried_at_head(blank, "+", head) == (0, 0)
    # Two identical blocks against ONE occurrence at head: counted as a
    # multiset, so the note cannot tell the reviewer that all of a resolution
    # ships when half of it does.
    twice = "@@ -1,4 +1,4 @@\n one\n+KEPT\n two\n+KEPT\n"
    assert m.blocks_carried_at_head(twice, "+", head) == (1, 2)


_PAD = "\n".join(f"pad{i}" for i in range(8))


def _strip_beside_an_invented_line(repo: Path, name: str) -> tuple[str, str]:
    """A merge whose resolution invents a line at the conflict AND, in a hunk of
    its own, strips the trailing whitespace neither side touched. The padding is
    what keeps the strip in a hunk of its own."""
    base = commit(repo, name, f"a\n{_PAD}\ntail  \n", "base")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, name, f"THEIRS\n{_PAD}\ntail  \n", "side change")
    git(repo, "checkout", "-q", "main")
    commit(repo, name, f"OURS\n{_PAD}\ntail  \n", "main change")
    res = subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0, "fixture must actually conflict"
    (repo / name).write_text(
        f"OURS\nTHEIRS\nINVENTED\n{_PAD}\ntail\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    return base, git(repo, "rev-parse", "HEAD").strip()


@pytest.mark.parametrize(
    "attrs",
    ["", "*.sh -whitespace\n", "*.sh whitespace=trailing-space\n"],
    ids=["no-rule", "whitespace-unset", "whitespace-mandated"],
)
def test_a_trailing_whitespace_strip_reaches_the_reviewer(repo: Path, attrs: str):
    """This report reads provenance and owns no formatting rule.

    A hunk that only strips trailing whitespace is still a delta neither parent
    wrote, so it stays in the fence for a human. Both cases here answer the
    same, which is what says no `whitespace` attribute is consulted.
    """
    commit(repo, ".gitattributes", attrs, "attrs")
    base, head = _strip_beside_an_invented_line(repo, "s.sh")

    out = report(repo, base, head)
    assert "INVENTED" in out, out
    assert "-tail  " in out, out


def test_a_superseded_file_reports_what_the_head_still_carries(repo: Path):
    """`Superseded at head:` says this resolution's delta does not SHIP. It never
    says the head lacks that content, and a reviewer who fills that gap by
    inference blocks on a line the head does carry. The counts are that
    evidence, and they must survive the file dropping out of the fence."""
    commit(repo, "lib.py", "self_signed_cert\n", "chore: add lib")
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text(
        "one\nOURS\nTHEIRS\nINVENTED\nthree\n", encoding="utf-8"
    )
    # A hand edit to a file neither side touched: this merge's own delta.
    (repo / "lib.py").write_text("changed\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = commit(repo, "lib.py", "self_signed_cert\n", "fix: put the fixture back")

    out = report(repo, base, head)
    assert "**Superseded at head:** `lib.py`" in out, out
    line = next(
        ln for ln in out.split("\n") if ln.startswith("**Head carriage:** `lib.py`")
    )
    assert "added here the PR head carries 0" in line, line
    assert "of the 1 it removed the head still carries 1" in line, line


def test_a_whole_file_take_says_what_the_other_parent_loses(repo: Path):
    """A resolution that takes ONE parent's whole file, with that merge as the
    head, ships exactly those bytes — so "nothing of this resolution's delta to
    it ships" is false, and it stands the reviewer down on the one file this
    merge decided. What is gone is the OTHER parent's change to the file since
    the merge-base, and that is what the note owes the reviewer."""
    # `f.txt` carries an invented line, so the report renders at all; `lib.py` is
    # the file under test.
    (repo / "lib.py").write_text("def a():\n    pass\n", encoding="utf-8")
    base = commit(repo, "f.txt", "one\ntwo\nthree\n", "base")
    git(repo, "checkout", "-q", "-b", "side")
    (repo / "lib.py").write_text(
        "def a():\n    pass\n\n\ndef test_b():\n    pass\n", encoding="utf-8"
    )
    commit(repo, "f.txt", "one\nTHEIRS\nthree\n", "side: add a test below it")
    git(repo, "checkout", "-q", "main")
    (repo / "lib.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    commit(repo, "f.txt", "one\nOURS\nthree\n", "main: change the body")
    res = subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        check=False,
    )
    assert res.returncode != 0, "fixture must actually conflict"
    # The resolution keeps the first parent's whole file, so `test_b` is dropped.
    (repo / "lib.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (repo / "f.txt").write_text(
        "one\nOURS\nTHEIRS\nINVENTED\nthree\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    out = report(repo, base, head)
    assert "**One side taken whole:** `lib.py`" in out, out
    assert "nothing of this resolution's delta to it ships" not in out, out
    # The hunks stay in the fence, so the dropped definition is readable there.
    assert "test_b" in out, out


def _binary_conflict_merge(repo: Path, resolution: str) -> tuple[str, str]:
    """A merge that conflicts on a BINARY path and on a text one.

    git renders the binary path as a section carrying only `remerge ` lines and
    no content — the shape `_notice_lines` classifies as a notice. `resolution`
    is what the text path is resolved to, so a caller can make the text half
    retire while the notice stands.
    """
    (repo / "blob.bin").write_bytes(b"\x00\x01BASE\x02\x00")
    base = commit(repo, "f.txt", "one\ntwo\nthree\n", "base")
    git(repo, "checkout", "-q", "-b", "side")
    (repo / "blob.bin").write_bytes(b"\x00\x01SIDE\x02\x00")
    commit(repo, "f.txt", "one\nTHEIRS\nthree\n", "side change")
    git(repo, "checkout", "-q", "main")
    (repo / "blob.bin").write_bytes(b"\x00\x01MAIN\x02\x00")
    commit(repo, "f.txt", "one\nOURS\nthree\n", "main change")
    subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        check=False,
    )
    (repo / "f.txt").write_text(resolution, encoding="utf-8")
    (repo / "blob.bin").write_bytes(b"\x00\x01MAIN\x02\x00")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    return base, git(repo, "rev-parse", "HEAD").strip()


def test_a_path_git_could_not_merge_is_reported(repo: Path):
    """git's conflict notice names where it gave up, which is where a wrong
    resolution is most likely. It carries no hunk by construction, so a filter
    that reads only the diff must not drop the section carrying it."""
    base, head = _binary_conflict_merge(repo, "one\nOURS\nTHEIRS\nINVENTED\nthree\n")
    out = report(repo, base, head)
    assert "Paths the mechanical merge could not resolve" in out
    assert "blob.bin" in out


def test_a_notice_survives_when_every_content_hunk_retires(repo: Path):
    """The regression this pins: the text path's delta traces to the parents and
    retires, leaving an empty diff, while the binary path's notice stands. A
    suppression keyed on the diff alone renders nothing and hides the merge from
    the sticky comment and from self_review.py alike."""
    # Both sides' lines, which the tracing filter retires as ordinary.
    base, head = _binary_conflict_merge(repo, "one\nOURS\nTHEIRS\nthree\n")
    out = report(repo, base, head)
    assert "Paths the mechanical merge could not resolve" in out, (
        "a merge git could not fully merge must not render as nothing"
    )
    assert "blob.bin" in out


def test_a_fully_retired_merge_with_no_notice_still_renders_nothing(repo: Path):
    """The other half of the same rule, so restoring the notice does not undo
    it: self_review.py reads a non-empty report as work to do."""
    base, _ = conflicting_merge(repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n")
    (repo / "f.txt").write_text("one\nOURS\nTHEIRS\nthree\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()
    assert report(repo, base, head).strip() == ""


def test_a_derived_path_keeps_its_anti_false_positive_notes(repo: Path):
    """A derived path is exempt from TRACING, not from every pass.

    Suppressing the whole annotation pass also drops the notes that exist to
    stop a wrong finding: `Corrected at head:` says an added line does not ship,
    and `Still in the merged file:` says a removed one only moved. A lockfile is
    the worst case, since a line reappearing verbatim elsewhere is ordinary.
    """
    commit(repo, ".gitattributes", "pnpm-lock.yaml -merge\n", "attrs")
    base, _ = conflicting_merge(
        repo, "one\nOURS\nthree\n", "one\nTHEIRS\nthree\n", name="pnpm-lock.yaml"
    )
    (repo / "pnpm-lock.yaml").write_text(
        "one\nOURS\nTHEIRS\nINVENTED\nthree\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    # A later commit undoes the resolution, exactly as a correction would.
    commit(
        repo, "pnpm-lock.yaml", "one\nOURS\nTHEIRS\nthree\n", "drop the invented line"
    )
    head = git(repo, "rev-parse", "HEAD").strip()

    out = report(repo, base, head)
    assert "**Derived from the merged tree:**" in out, out
    assert "**Corrected at head:**" in out, (
        "a derived path must still get the notes that prevent a wrong finding"
    )


KEEP = "def keep():\n    return 0\n"
OURS_DUP = 'def dup():\n    return "main"\n'
THEIRS_DUP = 'def dup():\n    return "side"\n'
ONLY_SIDE = "def only_side():\n    return 1\n"
_OURS_FN = 'dup() {\n  echo "main"\n}\n'
_THEIRS_FN = 'dup() {\n  echo "side"\n}\n'
_KEEP_FN = "keep() {\n  echo 0\n}\n"
_ONLY_SIDE_FN = "only_side() {\n  echo 1\n}\n"


def _same_name_both_sides(
    repo: Path,
    path: str = "t.py",
    keep: str = KEEP,
    ours: str = OURS_DUP,
    theirs: str = THEIRS_DUP,
    only_side: str = ONLY_SIDE,
) -> str:
    """Both parents add a top-level `dup` to PATH with different bodies, and
    `side` adds a second function only it has. Leaves the merge in progress and
    returns the merge-base sha."""
    base = commit(repo, path, keep, "base")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, path, f"{keep}\n\n{theirs}\n\n{only_side}", "side adds two")
    git(repo, "checkout", "-q", "main")
    commit(repo, path, f"{keep}\n\n{ours}", "main adds dup")
    res = subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0, "fixture must actually conflict"
    return base


def _resolve_as(repo: Path, text: str, path: str = "t.py") -> str:
    (repo / path).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    return git(repo, "rev-parse", "HEAD").strip()


def test_a_name_both_parents_added_survives_once_and_the_drop_is_explained(repo: Path):
    """Python binds the LAST `def`, so a file holding both copies collects one
    and silently drops the other. The union has to delete one, and no parent's
    commit explains that deletion — the signal a reviewer reads as an evil
    merge, and the one that vetoed a correct resolution."""
    base = _same_name_both_sides(repo)
    head = _resolve_as(repo, f"{KEEP}\n\n{OURS_DUP}\n\n{ONLY_SIDE}")

    out = report(repo, base, head)
    assert "Deduplicated by the merge:" in out
    assert "`dup`" in out


def test_a_bash_name_both_parents_added_gets_the_same_note(repo: Path):
    """The report runs under the job's `python3`, so the bash grammar is the
    one the pytest interpreter has: its bin directory leads PATH here."""
    base = _same_name_both_sides(
        repo,
        path="t.sh",
        keep=_KEEP_FN,
        ours=_OURS_FN,
        theirs=_THEIRS_FN,
        only_side=_ONLY_SIDE_FN,
    )
    head = _resolve_as(repo, f"{_KEEP_FN}\n{_OURS_FN}\n{_ONLY_SIDE_FN}", path="t.sh")

    out = report(repo, base, head, PATH=f"{Path(sys.executable).parent}:/usr/bin:/bin")
    assert "Deduplicated by the merge:" in out
    assert "`dup`" in out


def test_a_survivor_matching_NEITHER_parent_is_not_explained(repo: Path):
    """The fail-closed direction. The resolution rewrote the definition it kept,
    so its bytes are content neither parent wrote and nothing may retire the
    removal beside it."""
    base = _same_name_both_sides(repo)
    head = _resolve_as(
        repo, f'{KEEP}\n\ndef dup():\n    return "invented"\n\n\n{ONLY_SIDE}'
    )

    out = report(repo, base, head)
    assert out.strip(), "the fixture must still produce a report to annotate"
    assert "Deduplicated by the merge:" not in out


def test_a_removal_of_a_name_only_ONE_parent_defines_is_not_explained(repo: Path):
    """No collision, so dropping `dup` was a choice and stays under review."""
    base = commit(repo, "t.py", KEEP, "base")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "t.py", f"{KEEP}\n\n{THEIRS_DUP}\n\n{ONLY_SIDE}", "side adds two")
    git(repo, "checkout", "-q", "main")
    commit(repo, "t.py", f"{KEEP}\n\ndef other():\n    return 2\n", "main adds other")
    subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        text=True,
        check=False,
    )
    head = _resolve_as(repo, f"{KEEP}\n\ndef other():\n    return 2\n\n\n{ONLY_SIDE}")

    out = report(repo, base, head)
    assert out.strip(), "the fixture must still produce a report to annotate"
    assert "Deduplicated by the merge:" not in out


_SHARED_LOCK = """[[package]]
name = "zipfile-zstd"
version = "1.0.0"
dependencies = [{ name = "zstandard", marker = "python_full_version < '3.14'" }]
"""
_OURS_LOCK_ADD = '[[package]]\nname = "ours-only"\nversion = "1.0.0"\n'
_THEIRS_LOCK_ADD = '[[package]]\nname = "theirs-only"\nversion = "1.0.0"\n'
_RELOCKED = _SHARED_LOCK.replace(", marker = \"python_full_version < '3.14'\"", "")


def _lock_conflict(repo: Path) -> str:
    """Both parents append a package to `uv.lock`, and both keep the shared
    entry byte for byte. Leaves the merge in progress."""
    base = commit(repo, "uv.lock", _SHARED_LOCK, "base")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "uv.lock", f"{_SHARED_LOCK}\n{_THEIRS_LOCK_ADD}", "side locks one")
    git(repo, "checkout", "-q", "main")
    commit(repo, "uv.lock", f"{_SHARED_LOCK}\n{_OURS_LOCK_ADD}", "main locks one")
    res = subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0, "fixture must actually conflict"
    return base


def _resolve_lock_as(repo: Path, text: str) -> str:
    (repo / "uv.lock").write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    return git(repo, "rev-parse", "HEAD").strip()


def test_a_relock_that_drops_a_pin_BOTH_parents_carried_is_named(repo: Path):
    """agent-glovebox #5562: the merge dropped `zstandard`'s marker from an entry
    both parents carried identically, so no conflict existed on it and no
    resolution choice was made. The solver moved it, and the lockfile decides
    what gets installed."""
    base = _lock_conflict(repo)
    head = _resolve_lock_as(repo, f"{_RELOCKED}\n{_OURS_LOCK_ADD}\n{_THEIRS_LOCK_ADD}")

    out = report(repo, base, head)
    assert "Both parents agreed:" in out
    assert "`zipfile-zstd`" in out


def test_a_relock_that_only_unions_the_two_sides_names_nothing(repo: Path):
    """The false-positive direction: every entry the parents shared survives
    untouched, so the note must stay silent."""
    base = _lock_conflict(repo)
    head = _resolve_lock_as(
        repo, f"{_SHARED_LOCK}\n{_OURS_LOCK_ADD}\n{_THEIRS_LOCK_ADD}"
    )

    out = report(repo, base, head)
    assert out.strip(), "the fixture must still produce a report to annotate"
    assert "Both parents agreed:" not in out


def test_a_name_the_MERGE_BASE_already_binds_is_not_a_collision(repo: Path):
    """Both parents EDITED an existing definition, so the copy the merge dropped
    is an ordinary resolution choice that may have discarded behaviour."""
    base = commit(repo, "t.py", f"{KEEP}\n\ndef dup():\n    return 0\n", "base")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "t.py", f"{KEEP}\n\n{THEIRS_DUP}\n\n{ONLY_SIDE}", "side edits dup")
    git(repo, "checkout", "-q", "main")
    commit(repo, "t.py", f"{KEEP}\n\n{OURS_DUP}", "main edits dup")
    subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        text=True,
        check=False,
    )
    head = _resolve_as(repo, f"{KEEP}\n\n{OURS_DUP}\n\n{ONLY_SIDE}")

    out = report(repo, base, head)
    assert out.strip(), "the fixture must still produce a report to annotate"
    assert "Deduplicated by the merge:" not in out


def test_two_parents_adding_the_SAME_definition_still_names_the_collision(repo: Path):
    """The least ambiguous survivor case: the merged copy equals both parents,
    so the dropped copy is that same text and the removal is still forced."""
    base = commit(repo, "t.py", KEEP, "base")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "t.py", f"{KEEP}\n\n{OURS_DUP}\n\n{ONLY_SIDE}", "side adds dup")
    git(repo, "checkout", "-q", "main")
    commit(
        repo, "t.py", f"{KEEP}\n\ndef other():\n    return 2\n\n\n{OURS_DUP}", "main"
    )
    subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        text=True,
        check=False,
    )
    head = _resolve_as(
        repo,
        f"{KEEP}\n\ndef other():\n    return 2\n\n\n{OURS_DUP}\n\n{ONLY_SIDE}",
    )

    out = report(repo, base, head)
    assert "Deduplicated by the merge:" in out
    assert "`dup`" in out


def test_a_lock_entry_the_head_has_put_back_is_not_named(repo: Path):
    """A later commit restored the drifted entry, so it no longer ships and the
    reviewer must not be sent to read it."""
    base = _lock_conflict(repo)
    relocked = _SHARED_LOCK.replace(", marker = \"python_full_version < '3.14'\"", "")
    _resolve_lock_as(repo, f"{relocked}\n{_OURS_LOCK_ADD}\n{_THEIRS_LOCK_ADD}")
    head = commit(
        repo,
        "uv.lock",
        f"{_SHARED_LOCK}\n{_OURS_LOCK_ADD}\n{_THEIRS_LOCK_ADD}",
        "fix: restore the marker",
    )

    assert "Both parents agreed:" not in report(repo, base, head)


def test_a_package_name_that_could_break_its_span_is_counted_not_quoted(repo: Path):
    """A lockfile key is PR-controlled text. A name carrying a backtick would
    close its inline-code span and forge an annotation the reviewer trusts."""
    evil = '[[package]]\nname = "a`b"\nversion = "1.0.0"\ndependencies = ["x"]\n'
    base = commit(repo, "uv.lock", evil, "base")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "uv.lock", f"{evil}\n{_THEIRS_LOCK_ADD}", "side")
    git(repo, "checkout", "-q", "main")
    commit(repo, "uv.lock", f"{evil}\n{_OURS_LOCK_ADD}", "main")
    subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        text=True,
        check=False,
    )
    head = _resolve_lock_as(
        repo,
        '[[package]]\nname = "a`b"\nversion = "1.0.0"\ndependencies = []\n'
        f"\n{_OURS_LOCK_ADD}\n{_THEIRS_LOCK_ADD}",
    )

    out = report(repo, base, head)
    assert "Both parents agreed:" in out
    assert "cannot quote safely" in out
    assert "`a`b`" not in out


# ── the two new predicates, driven directly ──────────────────────────────────
# The `report()` cases above reach these through a real merge, which can only
# produce the shapes a merge produces. `changed_shared_entries` RETIRES nothing
# but sends a reviewer to a named package, and `forced_collisions` tells one why
# a removal was forced, so what matters for both is every shape they must
# REFUSE — and most of those a git merge cannot be made to write.
_TOP_LEVEL = 'X = 1\n\n\n@deco\ndef a():\n    return "a"\n\n\nclass C:\n    pass\n'


def test_a_definition_segment_starts_at_its_decorator():
    """The survivor comparison reads whole definitions, so a segment that began
    at the `def` would call two decorated copies equal."""
    found = _novelty()._python_definitions(_TOP_LEVEL)
    assert found["a"] == ['@deco\ndef a():\n    return "a"']
    assert set(found) == {"a", "C"}


def test_a_file_that_does_not_parse_names_no_definition():
    assert _novelty()._python_definitions("def (:\n") is None


_BASE_DUP = "def dup():\n    return 0\n"


@pytest.mark.parametrize(
    ("merged", "base", "ours", "theirs", "expected"),
    [
        pytest.param(
            OURS_DUP, "", OURS_DUP, THEIRS_DUP, ["dup"], id="survivor-is-ours"
        ),
        pytest.param(
            THEIRS_DUP, "", OURS_DUP, THEIRS_DUP, ["dup"], id="survivor-is-theirs"
        ),
        pytest.param(
            OURS_DUP,
            "",
            OURS_DUP,
            OURS_DUP,
            ["dup"],
            id="both-parents-added-the-same-definition",
        ),
        pytest.param(
            OURS_DUP,
            _BASE_DUP,
            OURS_DUP,
            THEIRS_DUP,
            [],
            id="the-base-already-binds-it-so-both-parents-EDITED",
        ),
        pytest.param(
            'def dup():\n    return "new"\n',
            "",
            OURS_DUP,
            THEIRS_DUP,
            [],
            id="survivor-matches-neither-parent",
        ),
        pytest.param(
            OURS_DUP, "", OURS_DUP, KEEP, [], id="only-one-parent-binds-the-name"
        ),
        pytest.param(
            f"{OURS_DUP}\n\n{THEIRS_DUP}",
            "",
            OURS_DUP,
            THEIRS_DUP,
            [],
            id="merged-file-still-binds-it-twice",
        ),
        pytest.param(
            OURS_DUP,
            "",
            f"{OURS_DUP}\n\n{THEIRS_DUP}",
            THEIRS_DUP,
            [],
            id="a-parent-binds-it-twice",
        ),
        pytest.param("def (:\n", "", OURS_DUP, THEIRS_DUP, [], id="unparseable"),
    ],
)
def test_forced_collisions_refuses_every_ambiguity(
    merged, base, ours, theirs, expected
):
    """A wrong name tells the reviewer a real deletion was forced, so the base
    must not bind it, the merged file must bind it once, each parent once, and
    the survivor must be one parent's own bytes."""
    m = _novelty()
    blobs = m.ParentBlobs(base, ours, theirs)
    assert m.forced_collisions("t.py", merged, blobs) == expected


@pytest.mark.parametrize(
    ("merged", "base", "ours", "theirs", "expected"),
    [
        pytest.param(
            _OURS_FN, "", _OURS_FN, _THEIRS_FN, ["dup"], id="survivor-is-ours"
        ),
        pytest.param(
            _THEIRS_FN, "", _OURS_FN, _THEIRS_FN, ["dup"], id="survivor-is-theirs"
        ),
        pytest.param(
            _OURS_FN,
            'dup() {\n  echo "base"\n}\n',
            _OURS_FN,
            _THEIRS_FN,
            [],
            id="the-base-already-binds-it",
        ),
        pytest.param(
            _OURS_FN, "", _OURS_FN, _KEEP_FN, [], id="only-one-parent-binds-the-name"
        ),
        pytest.param(
            f"{_OURS_FN}\n{_THEIRS_FN}",
            "",
            _OURS_FN,
            _THEIRS_FN,
            [],
            id="merged-file-still-binds-it-twice",
        ),
        pytest.param(
            _OURS_FN,
            "",
            f"if true; then\n{_OURS_FN}fi\n",
            _THEIRS_FN,
            ["dup"],
            id="a-parent-binds-it-inside-an-if",
        ),
        pytest.param(
            _OURS_FN,
            "",
            f"{_OURS_FN}\n{_OURS_FN.rstrip()} && true\n",
            _THEIRS_FN,
            [],
            id="a-parent-binds-it-twice-once-under-a-list",
        ),
        pytest.param(
            'dup() {\n  echo "new"\n}\n',
            "",
            _OURS_FN,
            _THEIRS_FN,
            [],
            id="survivor-matches-neither-parent",
        ),
        pytest.param(
            _OURS_FN,
            "",
            f"{_OURS_FN}\n{_THEIRS_FN}",
            _THEIRS_FN,
            [],
            id="a-parent-binds-it-twice",
        ),
        pytest.param(
            _OURS_FN,
            "",
            _OURS_FN,
            'function dup {\n  echo "side"\n}\n',
            ["dup"],
            id="the-function-keyword-spelling-binds-the-same-name",
        ),
        pytest.param(
            f"{_OURS_FN.rstrip()}; ours_only=1\n",
            "",
            _OURS_FN,
            _THEIRS_FN,
            ["dup"],
            id="a-statement-appended-on-the-closing-line-leaves-the-survivor-exact",
        ),
        pytest.param(
            'function "dup`x" {\n  echo "main"\n}\n',
            "",
            'function "dup`x" {\n  echo "main"\n}\n',
            'function "dup`x" {\n  echo "side"\n}\n',
            [],
            id="a-name-the-note-cannot-quote-is-not-counted",
        ),
        pytest.param("dup() {\n", "", _OURS_FN, _THEIRS_FN, [], id="unparseable"),
    ],
)
def test_forced_collisions_reads_bash_functions_by_the_same_rule(
    merged, base, ours, theirs, expected
):
    """Bash runs the last definition of a name, as Python binds the last `def`,
    so a shell file gets the same note under the same refusals. A suffix-less
    script is known by the shebang of the text itself."""
    m = _novelty()
    for path in ("t.sh", "t.bash"):
        blobs = m.ParentBlobs(base, ours, theirs)
        assert m.forced_collisions(path, merged, blobs) == expected
    shebang = "#!/usr/bin/env bash\n"
    with_shebang = [f"{shebang}{t}" if t else "" for t in (merged, base, ours, theirs)]
    blobs = m.ParentBlobs(*with_shebang[1:])
    assert m.forced_collisions("hook", with_shebang[0], blobs) == expected


def test_forced_collisions_answers_empty_for_a_language_no_reader_covers():
    m = _novelty()
    blobs = m.ParentBlobs("", _OURS_FN, _THEIRS_FN)
    assert m.forced_collisions("t.rb", _OURS_FN, blobs) == []


def test_forced_collisions_answers_empty_for_bash_when_no_parser_is_installed(
    monkeypatch,
):
    """The report runs under whatever `python3` a caller's job has, so no
    parser reads as no note, never as a crash that discards the resolution."""
    m = _novelty()
    monkeypatch.setattr(sys.modules["_undefined_command"], "_reader", lambda: None)
    blobs = m.ParentBlobs("", _OURS_FN, _THEIRS_FN)
    assert m.forced_collisions("t.sh", _OURS_FN, blobs) == []


# ── a definition one parent deleted, and the merge carried the deletion ───────
_GONE_FN = "gone() {\n  echo 1\n}\n"
_GONE_EDITED_FN = "gone() {\n  echo 2\n}\n"
_BASE_TWO_FN = f"{_KEEP_FN}\n{_GONE_FN}"


@pytest.mark.parametrize(
    ("merged", "base", "ours", "theirs", "expected"),
    [
        pytest.param(
            _KEEP_FN,
            _BASE_TWO_FN,
            _BASE_TWO_FN,
            _KEEP_FN,
            [("gone", (2,), False)],
            id="one-parent-deleted-it-and-the-merge-carried-that",
        ),
        pytest.param(
            _BASE_TWO_FN,
            _BASE_TWO_FN,
            _BASE_TWO_FN,
            _KEEP_FN,
            [],
            id="the-merged-file-still-binds-it",
        ),
        pytest.param(
            _KEEP_FN,
            _KEEP_FN,
            f"{_KEEP_FN}\n{_GONE_FN}",
            _KEEP_FN,
            [],
            id="the-base-never-bound-it",
        ),
        pytest.param(
            _KEEP_FN,
            _BASE_TWO_FN,
            _BASE_TWO_FN,
            _BASE_TWO_FN,
            [],
            id="both-parents-still-bind-it-so-the-resolution-deleted-it",
        ),
        pytest.param(
            _KEEP_FN,
            _BASE_TWO_FN,
            _KEEP_FN,
            _KEEP_FN,
            [("gone", (1, 2), False)],
            id="both-parents-deleted-it",
        ),
        pytest.param(
            _KEEP_FN,
            _BASE_TWO_FN,
            f"{_KEEP_FN}\n{_GONE_EDITED_FN}",
            _KEEP_FN,
            [("gone", (2,), True)],
            id="the-surviving-parent-edited-what-the-other-deleted",
        ),
        pytest.param(
            "gone() {\n",
            _BASE_TWO_FN,
            _BASE_TWO_FN,
            _KEEP_FN,
            [],
            id="unparseable-merged-text",
        ),
        pytest.param(
            _KEEP_FN,
            _BASE_TWO_FN,
            "gone() {\n",
            _KEEP_FN,
            [],
            id="unparseable-parent",
        ),
    ],
)
def test_carried_deletions_names_only_a_deletion_a_parent_made(
    merged, base, ours, theirs, expected
):
    """A wrong name tells the reviewer a removal was one parent's own. So the
    base must bind the name, a parent must no longer bind it, and the merged
    file must not bind it either — and the answer says WHICH parent deleted it,
    since the note names that side."""
    m = _novelty()
    for path in ("t.sh", "t.bash"):
        blobs = m.ParentBlobs(base, ours, theirs)
        assert m.carried_deletions(path, merged, blobs) == expected


def test_carried_deletions_reads_python_by_the_same_rule():
    """Python is the other grammar `_definitions` covers, so a `def` one parent
    dropped answers the same way a bash function does."""
    m = _novelty()
    base = f"{KEEP}\n\n{ONLY_SIDE}"
    blobs = m.ParentBlobs(base, base, KEEP)
    assert m.carried_deletions("t.py", KEEP, blobs) == [("only_side", (2,), False)]
    assert m.carried_deletions("t.py", base, blobs) == []


_MOVED = f"{KEEP}\n\nclass Host:\n    def only_side(self):\n        return 1\n"


def test_a_definition_one_parent_moved_is_not_that_parents_deletion():
    """`_definitions` reads top level only, so a `def` moved into a class leaves
    its map without being retired. The parent's text still spells the name, and
    a note built on the map alone would stand the reviewer down on a definition
    that is still there."""
    m = _novelty()
    base = f"{KEEP}\n\n{ONLY_SIDE}"
    assert m.carried_deletions("t.py", _MOVED, m.ParentBlobs(base, _MOVED, base)) == []
    # The other parent retired it, so the move is the change the deletion takes
    # with it — `sibling_edited`, the one thing the note does not stand down on.
    blobs = m.ParentBlobs(base, KEEP, _MOVED)
    assert m.carried_deletions("t.py", KEEP, blobs) == [("only_side", (1,), True)]


def test_a_bash_function_one_parent_deleted_is_named_as_that_parents_deletion(
    repo: Path,
):
    """The false blocking finding this note answers: the surviving hunk removes
    a function the BRANCH retired, and a reviewer with no git reads that removal
    as a dropped change from the base side."""
    base = commit(repo, "t.bash", _BASE_TWO_FN, "base")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "t.bash", _KEEP_FN, "side deletes gone")
    git(repo, "checkout", "-q", "main")
    commit(repo, "t.bash", f"{_KEEP_FN}\n{_GONE_EDITED_FN}", "main edits gone")
    res = subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0, "fixture must actually conflict"
    head = _resolve_as(repo, _KEEP_FN, path="t.bash")
    side = git(repo, "rev-parse", "HEAD^2").strip()

    out = report(repo, base, head, PATH=f"{Path(sys.executable).parent}:/usr/bin:/bin")
    assert "Deleted by one parent:" in out
    assert f"`gone` by `{side[:12]}`" in out
    # `main` EDITED `gone` before `side` retired it, and that edit goes with the
    # definition — the one thing this note does not stand the reviewer down on.
    assert "also EDITED `gone`" in out


def test_the_note_names_both_parents_when_both_retired_the_definition():
    """The note's other spelling. A name BOTH parents retired has no surviving
    parent to name, so the note says so instead of blaming one sha."""
    notes = _notes()
    blobs = notes.ParentBlobs(_BASE_TWO_FN, _KEEP_FN, _KEEP_FN)
    out = "\n".join(
        notes.carried_deletion_note(
            "t.bash",
            _KEEP_FN,
            blobs,
            "91adff3fe8a3",
            ("aaaaaaaaaaaa", "bbbbbbbbbbbb"),
            "t.bash",
        )
    )
    assert "`gone` by both parents" in out
    assert "aaaaaaaaaaaa" not in out and "bbbbbbbbbbbb" not in out


_NPM_LOCK = '{"packages": {"a": {"version": "1"}, "b": {"version": "2"}}}'
_NPM_SCOPED = '{"packages": {"node_modules/@scope/bar": {"version": "1"}}}'
_NPM_V1 = '{"dependencies": {"a": {"version": "1"}}}'


@pytest.mark.parametrize(
    ("merged", "ours", "theirs", "path", "expected"),
    [
        pytest.param(
            _RELOCKED,
            _SHARED_LOCK,
            _SHARED_LOCK,
            "uv.lock",
            ["zipfile-zstd"],
            id="toml-entry-both-parents-shared",
        ),
        pytest.param(
            _RELOCKED,
            _SHARED_LOCK,
            _RELOCKED,
            "uv.lock",
            [],
            id="the-parents-disagree-so-the-merge-chose",
        ),
        pytest.param(
            '{"packages": {"a": {"version": "9"}}}',
            _NPM_LOCK,
            _NPM_LOCK,
            "package-lock.json",
            ["a", "b"],
            id="json-entries-the-merge-changed-and-dropped",
        ),
        pytest.param(
            _NPM_V1, _NPM_V1, _NPM_V1, "package-lock.json", [], id="json-v1-table"
        ),
        pytest.param("{", _NPM_LOCK, _NPM_LOCK, "package-lock.json", [], id="bad-json"),
        pytest.param(
            "[]",
            _NPM_LOCK,
            _NPM_LOCK,
            "package-lock.json",
            [],
            id="json-that-is-not-an-object",
        ),
        pytest.param(
            '{"packages": {"node_modules/@scope/bar": {"version": "2"}}}',
            _NPM_SCOPED,
            _NPM_SCOPED,
            "package-lock.json",
            ["node_modules/@scope/bar"],
            id="an-npm-key-carrying-a-slash-and-an-at-sign",
        ),
        pytest.param(
            '{"other": 1}',
            _NPM_LOCK,
            _NPM_LOCK,
            "package-lock.json",
            [],
            id="json-with-no-package-table",
        ),
        pytest.param("[[", _SHARED_LOCK, _SHARED_LOCK, "uv.lock", [], id="bad-toml"),
        pytest.param(
            'package = "x"',
            _SHARED_LOCK,
            _SHARED_LOCK,
            "uv.lock",
            [],
            id="toml-package-is-not-a-list",
        ),
        pytest.param(
            '[[package]]\nversion = "1"\n',
            _SHARED_LOCK,
            _SHARED_LOCK,
            "uv.lock",
            [],
            id="toml-entry-with-no-name",
        ),
        pytest.param(
            f"{_SHARED_LOCK}\n{_SHARED_LOCK}",
            _SHARED_LOCK,
            _SHARED_LOCK,
            "uv.lock",
            [],
            id="one-name-bound-twice",
        ),
        pytest.param(
            _SHARED_LOCK,
            _SHARED_LOCK,
            _SHARED_LOCK,
            "yarn.lock",
            [],
            id="a-format-with-no-parser-here",
        ),
    ],
)
def test_changed_shared_entries_refuses_what_it_cannot_read(
    merged, ours, theirs, path, expected
):
    """A wrong entry name sends a reviewer to the wrong package, so a file this
    cannot parse, a table it does not recognise, and a name bound twice each
    drop the whole file."""
    assert _lockentries().changed_shared_entries(merged, ours, theirs, path) == expected


def test_a_taken_whole_file_survives_every_hunk_retiring(repo: Path):
    """The case the note exists for is the one that used to discard it. When the
    merge takes one parent's bytes, the remerge diff is that parent's own edit
    with the markers removed — so every hunk retires as parent-traced, the diff
    empties, and dropping the section here would hide the drop in exactly the
    merge where nothing else names it."""
    base = commit(repo, "f.txt", "one\ntwo\nthree\n", "base")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "f.txt", "one\nthree\n", "side: drop the middle line")
    git(repo, "checkout", "-q", "main")
    commit(repo, "f.txt", "one\nOURS\nthree\n", "main: change the middle line")
    res = subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        check=False,
    )
    assert res.returncode != 0, "fixture must actually conflict"
    # Parent1's file, byte for byte: nothing of side's deletion survives.
    (repo / "f.txt").write_text("one\nOURS\nthree\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    head = git(repo, "rev-parse", "HEAD").strip()

    out = report(repo, base, head)
    assert "**One side taken whole:** `f.txt`" in out, out


def _take_whole_dropping_lib(repo: Path, side_lib: str, main_lib: str) -> str:
    """A merge that takes `main`'s whole `lib.py`, dropping what `side` did to
    it. `f.txt` carries an invented line so the section renders at all. Returns
    the merge base."""
    (repo / "lib.py").write_text(
        "def a():\n    pass\n\n\ndef z():\n    pass\n", encoding="utf-8"
    )
    base = commit(repo, "f.txt", "one\ntwo\nthree\n", "base")
    git(repo, "checkout", "-q", "-b", "side")
    (repo / "lib.py").write_text(side_lib, encoding="utf-8")
    commit(repo, "f.txt", "one\nTHEIRS\nthree\n", "side: add tests to lib.py")
    git(repo, "checkout", "-q", "main")
    (repo / "lib.py").write_text(main_lib, encoding="utf-8")
    commit(repo, "f.txt", "one\nOURS\nthree\n", "main: change a()'s body")
    res = subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "side"],
        capture_output=True,
        check=False,
    )
    assert res.returncode != 0, "fixture must actually conflict"
    (repo / "lib.py").write_text(main_lib, encoding="utf-8")
    (repo / "f.txt").write_text(
        "one\nOURS\nTHEIRS\nINVENTED\nthree\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    return base


SIDE_LIB_TWO_TESTS = (
    "def a():\n    pass\n\n\ndef test_b():\n    pass\n"
    "\n\ndef z():\n    pass\n\n\ndef test_c():\n    pass\n"
)
MAIN_LIB = "def a():\n    return 1\n\n\ndef z():\n    pass\n"


def test_a_whole_file_take_the_head_put_back_raises_nothing(repo: Path):
    """The defect this closes: `taken_whole` reads the merge and its parents, so
    a later commit that restores the dropped side's work leaves the reviewer
    told to say what the drop loses. The finding then repeats on every push and
    no commit retires it, while the gate holding the merge promises the
    opposite."""
    base = _take_whole_dropping_lib(repo, SIDE_LIB_TWO_TESTS, MAIN_LIB)
    # Both dropped blocks back, over a body the mechanical merge does not carry,
    # so no other pass can be what retires this.
    head = commit(
        repo,
        "lib.py",
        "def a():\n    return 2\n\n\ndef test_b():\n    pass\n"
        "\n\ndef z():\n    pass\n\n\ndef test_c():\n    pass\n",
        "fix: put the dropped tests back",
    )

    out = report(repo, base, head)
    assert "**One side taken whole:**" not in out, out
    assert "**Superseded at head:** `lib.py`" not in out, out


def test_a_whole_file_take_the_head_put_back_IN_PART_keeps_the_note(repo: Path):
    """A partial restore is still a drop, so the annotation stays — with the
    counts that scope the finding to the block the head does NOT carry."""
    base = _take_whole_dropping_lib(repo, SIDE_LIB_TWO_TESTS, MAIN_LIB)
    head = commit(
        repo,
        "lib.py",
        "def a():\n    return 2\n\n\ndef test_b():\n    pass\n\n\ndef z():\n    pass\n",
        "fix: put one dropped test back",
    )

    out = report(repo, base, head)
    line = next(
        ln for ln in out.split("\n") if ln.startswith("**One side taken whole:**")
    )
    assert "carries 1 of the 2 block(s)" in line, line
    assert "Raise a finding only about the rest." in line, line


def test_a_whole_file_take_the_head_left_alone_gains_no_counts(repo: Path):
    """The head carries none of the drop, so the annotation reads exactly as it
    did before the head became evidence."""
    base = _take_whole_dropping_lib(repo, SIDE_LIB_TWO_TESTS, MAIN_LIB)
    head = commit(repo, "other.txt", "unrelated\n", "chore: touch another file")

    out = report(repo, base, head)
    line = next(
        ln for ln in out.split("\n") if ln.startswith("**One side taken whole:**")
    )
    assert "block(s)" not in line, line


def _taken_whole_from_main(repo: Path, side_texts: list[str], main_text: str) -> str:
    """The report of a merge that takes main's whole `f.txt`, after side made
    one commit per entry of SIDE_TEXTS."""
    base = commit(repo, "f.txt", "dep = a\nbody\n", "base")
    git(repo, "checkout", "-q", "-b", "side")
    for number, text in enumerate(side_texts, 1):
        commit(repo, "f.txt", text, f"side commit {number}")
    git(repo, "checkout", "-q", "main")
    commit(repo, "f.txt", main_text, "main change")
    git(repo, "merge", "-q", "--no-commit", "--no-ff", "-s", "ours", "side")
    git(repo, "commit", "-q", "-m", "merge side")
    return report(repo, base, git(repo, "rev-parse", "HEAD").strip())


def _side_block(out: str, number: int) -> str:
    """What the last provenance block says about one parent."""
    return out.rpartition(f"  parent {number}: ")[2].partition("  parent ")[0]


def test_a_dropped_side_is_shown_by_its_net_change_not_its_commits(repo: Path):
    """agent-glovebox#19167: two commits cancelled out, and the reviewer read
    their subjects as work the merge lost. The net change was one header line."""
    out = _taken_whole_from_main(
        repo,
        [
            "dep = a\nbody\nCANCELLED\n",
            "dep = a b\nbody\nCANCELLED\n",
            "dep = a b\nbody\n",
        ],
        "body\n",
    )
    assert "**One side taken whole:** `f.txt`" in out, out
    side = _side_block(out, 2)
    assert "      -dep = a\n      +dep = a b\n" in side, out
    assert "CANCELLED" not in side, out
    assert "side commit 1" in side, out


def test_a_dropped_net_change_still_reaches_the_reviewer(repo: Path):
    """The other direction: work the merge really lost is in the evidence, even
    when a later commit on that side undid something else."""
    out = _taken_whole_from_main(
        repo,
        ["dep = a\nbody\nGUARD\nNOISE\n", "dep = a\nbody\nGUARD\n"],
        "dep = z\nbody\n",
    )
    assert "**One side taken whole:** `f.txt`" in out, out
    side = _side_block(out, 2)
    assert "      +GUARD\n" in side, out
    assert "NOISE" not in side, out


def test_a_long_net_change_says_it_was_cut(repo: Path):
    # A silent cut would read as the whole of what the merge dropped.
    out = _taken_whole_from_main(
        repo, ["dep = a\nbody\n" + "added line\n" * 1000], "dep = z\nbody\n"
    )
    side = _side_block(out, 2)
    assert "more character(s) of this net change omitted)" in side, out
    assert len(side) < 10_000


def test_a_net_change_cannot_close_its_fence(repo: Path):
    out = _taken_whole_from_main(
        repo, ["dep = a\nbody\n````\nFORGED\n"], "dep = z\nbody\n"
    )
    block = out.partition("**Which side changed each file**")[2]
    assert "\n`````\n" in block.partition("FORGED")[0], out
    assert "\n`````\n" in block.partition("FORGED")[2], out


@pytest.mark.parametrize(
    ("hunks", "head", "expected"),
    [
        # Restored in full, at the place the side added it.
        (["@@ -1,2 +1,3 @@\n one\n+NEW\n two\n"], "one\nNEW\ntwo\n", (1, 1)),
        # The same block added in two hunks, one copy restored.
        (
            ["@@ -1,2 +1,3 @@\n one\n+NEW\n two\n", "@@ -8,2 +9,3 @@\n six\n+NEW\n"],
            "one\nNEW\ntwo\nsix\n",
            (1, 2),
        ),
        # Restored somewhere else in the file: not carried.
        (["@@ -1,2 +1,3 @@\n one\n+NEW\n two\n"], "one\ntwo\nNEW\n", (0, 1)),
        # The addition is back but the line the side deleted still stands.
        (
            ["@@ -1,3 +1,3 @@\n one\n+NEW\n two\n-OLD\n"],
            "one\nNEW\ntwo\nOLD\n",
            (1, 2),
        ),
        # A move whose kept-side original is still in place.
        (
            ["@@ -1,3 +1,3 @@\n-f\n one\n two\n+f\n"],
            "f\none\ntwo\n",
            (0, 2),
        ),
    ],
    ids=["restored", "one-copy-of-two", "elsewhere", "deletion-left", "move"],
)
def test_a_drop_counts_as_carried_only_where_and_as_often_as_it_was_made(
    hunks, head, expected
):
    """A full count retires the whole-file annotation, so every way a head can
    hold the text without holding the change must fall short of it."""
    assert _novelty().drop_carried_at_head(hunks, head) == expected


def _blobless_clone_whose_server_lost_a_blob(tmp_path: Path) -> tuple[Path, str, str]:
    """A blobless clone of a repository holding two hand-resolved merges, one per
    file, after the SERVER lost the blob its first merge's rebuild reads.

    The clone is what a `filter: blob:none` checkout leaves: every commit and
    tree, no blob. Rebuilding a merge lazy-fetches the blobs it reads, and a blob
    the server cannot send fails that fetch the way GitHub's `upload-pack: not
    our ref` does. Returns (clone, base_sha, head_sha).
    """
    server = tmp_path / "server"
    server.mkdir()
    git(server, "init", "-q", "-b", "main")
    git(server, "config", "user.email", "t@t")
    git(server, "config", "user.name", "t")
    git(server, "config", "uploadpack.allowFilter", "true")
    (server / "b.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    base = commit(server, "a.txt", "one\ntwo\nthree\n", "base")
    lost = ""
    for name in ("a.txt", "b.txt"):
        git(server, "checkout", "-q", "-b", f"side-{name}", base)
        side = commit(server, name, f"one\nSIDE {name}\nthree\n", f"side {name}")
        git(server, "checkout", "-q", "main")
        commit(server, name, f"one\nMAIN {name}\nthree\n", f"main {name}")
        subprocess.run(
            ["git", "-C", str(server), "merge", "--no-edit", side],
            capture_output=True,
            check=False,
        )
        commit(server, name, "one\nRESOLVED\nthree\n", f"merge {name}")
        if name == "a.txt":
            lost = git(server, "rev-parse", f"{side}:{name}").strip()
    head = git(server, "rev-parse", "HEAD").strip()
    clone = tmp_path / "clone"
    git(
        tmp_path,
        "clone",
        "-q",
        "--no-checkout",
        "--filter=blob:none",
        f"file://{server}",
        "clone",
    )
    # Loose objects: this server never packed, so the blob is one file.
    (server / ".git" / "objects" / lost[:2] / lost[2:]).unlink()
    return clone, base, head


def test_a_merge_whose_blob_the_server_will_not_send_is_named_and_the_rest_reported(
    tmp_path: Path,
):
    """A blobless clone fetches the blobs a rebuild reads on demand. When the
    server refuses one, that ONE merge is unreadable here; the other merge's
    section must still render, and the report must still exit 0. Only the
    PR-comment caller, the one that sets a byte cap, gets this downgrade."""
    clone, base, head = _blobless_clone_whose_server_lost_a_blob(tmp_path)
    res = _run_report(
        clone,
        base=base,
        head=head,
        REMERGE_REPORT_MAX_BYTES="100000",
        PATH=f"{Path(sys.executable).parent}:/usr/bin:/bin:/usr/local/bin",
    )
    assert res.returncode == 0, res.stderr
    first, second = git(
        clone, "rev-list", "--merges", "--reverse", f"{base}..{head}"
    ).split()
    assert f"<code>{first[:12]}</code>" in res.stdout
    assert "UNREADABLE" in res.stdout.split(f"<code>{second[:12]}</code>")[0]
    assert "RESOLVED" in res.stdout.split(f"<code>{second[:12]}</code>")[1]


def test_an_audit_run_stays_fail_loud_on_an_unreadable_merge(tmp_path: Path):
    """An uncapped run is an audit caller. It must exit non-zero on a merge it
    cannot read, and must never record that merge in `--shas-out` as covered."""
    clone, base, head = _blobless_clone_whose_server_lost_a_blob(tmp_path)
    shas = tmp_path / "shas.txt"
    res = _run_report(
        clone,
        "--shas-out",
        str(shas),
        base=base,
        head=head,
        PATH=f"{Path(sys.executable).parent}:/usr/bin:/bin:/usr/local/bin",
    )
    assert res.returncode != 0
    assert "not our ref" in res.stderr or "promisor remote" in res.stderr
    assert not shas.exists()


def test_a_failure_that_is_not_a_missing_object_still_exits_nonzero():
    """Only the refused-object signature is downgraded to a named merge. Every
    other git failure keeps the loud exit, so a real defect never reads as one
    unreadable merge."""
    renderer = _renderer()
    with pytest.raises(SystemExit) as raised:
        renderer._capture("git", "rev-parse", "--verify", "no-such-revision")
    assert not isinstance(raised.value, renderer.MergeObjectsUnavailable)
