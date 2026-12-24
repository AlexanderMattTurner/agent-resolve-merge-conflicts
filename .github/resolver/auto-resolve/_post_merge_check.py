"""The CALLING repository's check over the whole MERGED tree.

PROBLEM CLASS — a merge that keeps BOTH parents' definition of one name. Git
reports no conflict, and every other check the bundle step runs reads one path at
a time, so nothing notices until something reads the tree as a PROGRAM
(agent-glovebox #4340: a duplicated `_agent_home` made the module fail at import,
reddening pytest, pyright and kcov together). The caller names the command
through the workflow's `post-merge-check-command` input. A caller that names none
gets `merged-syntax-check.py`, which parses every file the merge brought in.

A finding the check REPORTS does not refuse the resolution. The resolution lands on
the pull request's own head, so its own checks read exactly this tree and report the
same finding, on a branch whose conflict is already resolved. Refusing throws the
resolve away and hands a human the conflict AND the finding. The same holds for a
budget that runs out, a check that reached no verdict, or a check that WRITES: the
write is reverted instead (agent-glovebox#6031).

`run` RETURNS the finding rather than publishing it. The sticky pull-request comment
belongs to whichever job ends the run, and `land` rewrites it unconditionally on the
push path — the one path this reports on — so a comment written here is overwritten
minutes later and the author reads "auto-resolved" and nothing else. The caller puts
the returned text in the bundle, beside `carried-hook-failed`, and `land` renders it
into the comment it does write.
"""

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _caller_command import (  # noqa: I001  # pylint: disable=wrong-import-position
    configured_argv,
)
from _git_io import (  # pylint: disable=wrong-import-position
    bound_repo,
    git,
    git_bytes,
    git_result,
    git_status,
)
from _refusal import (  # pylint: disable=wrong-import-position
    fail,
    report_block,
    run_bounded,
)
from _pre_pass import (  # pylint: disable=wrong-import-position
    untrusted_head,
)
from _tool_verdict import (  # pylint: disable=wrong-import-position
    never_produced_a_verdict,
)

# ONE wall-clock budget for every invocation below — the check, the check again
# over what the repair pass wrote, the two parent runs that attribute a failure,
# and that whole set again once the self-review fixer rewrites the tree. Unbounded,
# they spend the resolve job's whole `timeout-minutes` and GitHub kills the run
# after the model has resolved the conflict and before anything is pushed
# (agent-glovebox #5568: two consecutive runs, 57 minutes each, neither pushing).
_BUDGET_ENV = "POST_MERGE_CHECK_BUDGET_SECONDS"
_DEFAULT_BUDGET_SECONDS = 600.0
# The instant the runner kills the resolve job, and what that job keeps for what
# still has to happen after this check. `auto-resolve.yaml` writes both. The
# reserve is in MINUTES because the step it pays for takes `timeout-minutes` and
# reads this same variable, and workflow expressions have no arithmetic.
_JOB_DEADLINE_ENV = "AUTO_RESOLVE_JOB_DEADLINE_EPOCH"
_JOB_RESERVE_ENV = "POST_MERGE_CHECK_RESERVE_MINUTES"


# The check a caller that names none gets. It PARSES the files the merge brought in
# and executes nothing from the tree, so it is safe in the job holding credentials.
_DEFAULT_CHECK = [
    sys.executable,
    str(Path(__file__).resolve().parent / "merged-syntax-check.py"),
]
_DEFAULT_NAME = "merged-syntax-check.py"


def _budget_seconds() -> float:
    return float(os.environ.get(_BUDGET_ENV) or _DEFAULT_BUDGET_SECONDS)


def _job_seconds_left() -> float | None:
    """What the resolve job has left, less what it keeps for its own tail.

    None when nothing stamped a deadline — a lone call outside the job, and the
    tests. The stamp is EPOCH seconds because that is what a shell can write, so
    it is read against `time.time` and the difference is what crosses to the
    monotonic clock every other deadline here is on.
    """
    raw = os.environ.get(_JOB_DEADLINE_ENV, "").strip()
    # ASCII digits only, the same form _hook_gate reads its own stamp in: a
    # str.isdigit() that accepts "²" reaches an int() that rejects it.
    if not re.fullmatch(r"[0-9]+", raw):
        return None
    reserve = float(os.environ.get(_JOB_RESERVE_ENV) or 0.0) * 60.0
    return int(raw) - time.time() - reserve


def new_budget() -> float:
    """The absolute deadline every invocation in one resolve shares.

    Stamped ONCE by the caller and passed to each `run` below, so the two top-level
    runs draw on one budget instead of a budget each.

    INVARIANT: this check can never push the resolve job past its own
    `timeout-minutes`. The configured budget is a CEILING, and the job's remaining
    wall clock is the other one — a run killed at the job's cap pushes nothing at
    all, which costs the caller the resolution as well as the check.
    """
    budget = _budget_seconds()
    job_left = _job_seconds_left()
    if job_left is not None:
        budget = min(budget, job_left)
    return time.monotonic() + budget


def _left(deadline: float) -> float:
    """Seconds still owed to the caller's command, never below a millisecond.

    Only `None` reads to `subprocess` as no timeout, so the floor is not what keeps
    the bound: `run` refuses a spent deadline outright, and this covers the sliver
    an attribution run can still be under."""
    return max(0.001, deadline - time.monotonic())


class TreeState(NamedTuple):
    """Everything the post-merge check could change, read before and after it runs.

    Content, not status letters: a path already staged as modified keeps the same
    `M ` line when a second write changes its bytes. Not `write-tree` either — it
    refuses an unmerged index, and this must answer in every state."""

    index: str  # the mode, blob and stage of every path git tracks
    worktree: str  # the worktree's own difference from that index
    untracked: str  # every path git tracks nothing about yet


def _tree_state() -> TreeState:
    return TreeState(
        git("ls-files", "--stage"), git("diff"), git("status", "--porcelain")
    )


def _check_env(timeout: float) -> dict[str, str]:
    """This process's environment, naming the seconds THIS run of the check has.

    The configured budget covers every run in one resolve, so a later run gets
    less of it. A command told the whole budget plans for time it does not have,
    and is killed before it reports."""
    return {**os.environ, _BUDGET_ENV: str(int(timeout))}


def _read_the_tree(argv: list[str], timeout: float) -> subprocess.CompletedProcess:
    """Run the caller's check, echoing its report as it lands in the job log.

    Captured rather than inherited, because the repair pass needs the report as
    text: a pass handed no report has nothing to fix for.

    No shell stands between the run and the command, so one the runner cannot
    execute RAISES. That is read as the status a shell would return (127 absent,
    126 not executable), so it meets the same no-verdict arm as one a shell ran.
    A command that overruns `timeout` raises too, and `run` turns that into a
    finding.
    """
    try:
        done = run_bounded(argv, timeout, env=_check_env(timeout))
    except OSError as exc:
        status = _NOT_FOUND if isinstance(exc, FileNotFoundError) else 126
        done = subprocess.CompletedProcess(argv, status, "", f"{argv[0]}: {exc}\n")
    print(done.stdout + done.stderr, end="")
    sys.stdout.flush()
    return done


# The status a shell returns for a command it could not find. Narrower than
# the 126 floor: 126 is found-but-not-executable, which no absent file produces.
_NOT_FOUND = 127


def _absent_script(argv: list[str]) -> str:
    """The script the caller's command names that this MERGED TREE does not hold.

    A branch whose head and base both fork from before the check script landed
    carries no such file, so `bash <it>` exits 127 and reads as a missing tool. It
    is neither: that branch configured no check, and it cannot add one — the file
    it lacks is on the default branch, which is not its base.

    INVARIANT — a token counts only when it ENDS in a script extension, and this
    refusal to read a bare path is what stops the guard skipping a check that
    would have run. An ordinary check command carries path-shaped arguments that
    are not files in the worktree (`--changed-since origin/main`, `--junit-xml
    out/report.json`), and a wider rule reports `no check configured` for each."""
    return next(
        (
            token
            for token in argv
            if not token.startswith("-")
            and token.endswith((".sh", ".py", ".mjs", ".bash"))
            and not Path(token).exists()
        ),
        "",
    )


class ParentRun(NamedTuple):
    """What ONE parent's own run of the check said, for the comparison below."""

    failed: bool
    lines: Counter[str]  # the report's own lines, normalised by `_report_lines`


#: A parent that could not be evaluated. It failed nothing, and it explains nothing.
_SILENT = ParentRun(False, Counter())

#: The tree a report was produced in, spelled one way in every report. The parents
#: run in a scratch worktree and the merged tree in the job's checkout, so a check
#: that prints absolute paths names one finding two ways.
_TREE = "<tree>"
#: Every run of digits, elided before two reports are compared. A checker's output
#: carries a line number, a count and an elapsed time, and none of the three is
#: stable across two runs over two trees — `3481 tests collected in 6.98s` never
#: repeats — so comparing them verbatim reports every line of every report as new
#: and attribution can never fire. The cost is that two findings differing ONLY in
#: a number read as one; `_owners_of_the_failure` names no parent whose own report
#: shares nothing with the merged one, which is what bounds it.
_NUMBERS = re.compile(r"\d+")


def _report_lines(report: str, root: str) -> Counter[str]:
    """REPORT's non-blank lines, with the tree it names and its numbers elided.

    COUNTED, not a set. Eliding numbers takes the line number with them, so the
    same message at two places in the merged file reads as one line — and a base
    that printed it ONCE would then explain both. That is this module's own
    PROBLEM CLASS arriving through its attribution: a merge that keeps BOTH
    parents' definition of one name reports the same message twice.
    """
    return Counter(
        _NUMBERS.sub("#", text.replace(root, _TREE))
        for line in report.splitlines()
        if (text := line.rstrip())
    )


#: What a `uv sync` reads to decide the environment it builds. Equal bytes on
#: every one of them mean it would build the same one twice
#: (agent-glovebox#5999). `.python-version` picks the interpreter, and a sync
#: whose request the existing environment does not satisfy REPLACES that
#: environment rather than reusing it.
_ENVIRONMENT_INPUTS = ("uv.lock", "pyproject.toml", ".python-version")


def _reusable_environment(sha: str) -> str | None:
    """The workspace `.venv`, when SHA's own environment inputs are byte-for-byte
    the merged tree's. None otherwise.

    INVARIANT — the lockfile, the manifest and the interpreter pin are what
    decide what a `uv sync` installs, so equal bytes make the already-built
    environment the exact one this parent's run would build. An unequal byte on
    any of them means the parent needs its own, and this returns None so `uv`
    builds it. Absent on BOTH sides is equal: a caller that pins no interpreter
    must still reach the reuse.
    """
    venv = bound_repo() / ".venv"
    # The lockfile alone says this is a uv project at all.
    if not venv.is_dir() or not (bound_repo() / "uv.lock").is_file():
        return None
    for name in _ENVIRONMENT_INPUTS:
        here = bound_repo() / name
        mine = here.read_bytes() if here.is_file() else None
        if git_bytes("show", f"{sha}:{name}") != mine:
            return None
    return str(venv)


def _fails_on_its_own(argv: list[str], sha: str, timeout: float) -> ParentRun:
    """What this parent alone says about the check, in a scratch worktree.

    Only a REPORTED failure counts. A parent whose check cannot RUN there (a
    missing tool, or an unpinned dependency of the check's own interpreter) says
    nothing about who owns the failure, and neither does one that outlives what
    is left of the budget. The crash question is asked against the SCRATCH tree,
    while it still exists, because a module the parent itself provides is that
    parent's own broken sources rather than this job's provisioning."""
    shared = _reusable_environment(sha)
    # `UV_NO_SYNC` rides with the reuse. Without it the parent's `uv run` syncs
    # the shared environment against the scratch worktree and re-points the
    # editable install at a directory this function then deletes.
    env = {**_check_env(timeout), "PYTHONDONTWRITEBYTECODE": "1"}
    if shared is not None:
        env.update(UV_PROJECT_ENVIRONMENT=shared, UV_NO_SYNC="1")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch:
        tree = str(Path(scratch) / "parent")
        git("worktree", "add", "--detach", tree, sha)
        try:
            # A parent that cannot run the check must say NOTHING, so a raise
            # here must not end the whole run.
            done = run_bounded(argv, timeout, cwd=tree, env=env)
            crashed = never_produced_a_verdict(done, tree)
        except (OSError, subprocess.TimeoutExpired):
            # The check's own executable is absent from this parent, because one
            # side added it. RAISING here would kill a run that had a precise
            # refusal ready to publish, so this parent simply says nothing.
            return _SILENT
        finally:
            if git_status("worktree", "remove", "--force", tree):
                print(
                    "::warning::Could not remove the parent check's scratch worktree."
                )
    if crashed:
        return _SILENT
    return ParentRun(
        done.returncode != 0, _report_lines(done.stdout + done.stderr, tree)
    )


# What must remain of the budget before a parent run STARTS. Attribution is a
# nicety — it says who owns a failure the finding already names — so a sliver of
# budget buys a run that can only be killed, and two more checkouts to do it.
_ATTRIBUTION_FLOOR_SECONDS = 30.0


def _owners_of_the_failure(
    argv: list[str], head_sha: str, base_sha: str, deadline: float, merged: str
) -> list[str]:
    """The parents whose OWN failing report accounts for the merged tree's, so the
    merge is not the cause.

    Exit statuses cannot answer this. A base branch red for its own unrelated
    reason exits non-zero on any check, so reading the status alone lets it absorb
    the blame for a break the MERGE introduced: the finding then tells the author
    their break "already fails on the base branch", and sends them to a file where
    it does not happen. Three conditions replace that read, and each closes one way
    a parent is named for a failure it does not have:

    * a report to compare. A check that failed through its exit status alone says
      nothing that distinguishes its failure, so no parent can be shown to own it.
    * every merged line printed by some parent. One line neither printed is the
      merge's own. A parent whose check PASSED counts here and nowhere else: what
      it printed while passing is context rather than a finding, so a line it
      shares with the merged report is not something the merge introduced.
    * a line of that parent's own in the merged report, for each parent NAMED. A
      parent failing for something the merged tree does not report has a different
      failure, which the merge already fixes or never carried.
    """
    if deadline - time.monotonic() < _ATTRIBUTION_FLOOR_SECONDS:
        return []
    reported = _report_lines(merged, str(bound_repo()))
    if not reported:
        return []
    runs = [
        (name, _fails_on_its_own(argv, sha, _left(deadline)))
        for name, sha in (
            ("the base branch", base_sha),
            ("this pull request's head", head_sha),
        )
        if sha
    ]
    if reported - sum((run.lines for _, run in runs), Counter()):
        return []
    return [name for name, run in runs if run.failed and run.lines & reported]


# What must be left for a REPAIR pass, over and above the re-check it owes. A model
# pass shorter than this returns nothing usable, and one whose rewrite goes unread is
# worse than no pass at all: it edits the merged tree and leaves nothing to judge the
# edit. Run 35185352128 spent 11 minutes repairing a check that had already reported
# `reuse_sandboxes` missing and `test_lifecycle` failing, found the shared deadline
# gone, and DISCARDED that verdict — four wrong resolutions shipped saying nothing.
REPAIR_FLOOR_SECONDS = 120.0

if TYPE_CHECKING:
    from bundle import Bundle


# What the post-merge clock HOLDS BACK from the caller's check for the
# contradiction repair, when the deterministic probe says that repair is owed
# something: one floor for the pass, and one more for the re-check it runs over
# what the pass wrote. `repair_contradictions_once` halves whatever is left, so
# this is exactly what makes its half reach the floor.
CONTRADICTION_RESERVE_SECONDS = REPAIR_FLOOR_SECONDS * 2


def judge_the_merged_tree(step: "Bundle") -> None:
    """Every reader of the merged tree, paid out of ONE budget by ALLOCATION
    rather than by call order.

    PROBLEM CLASS — several spenders draw on one deadline first-come, so the last
    one asked starves however much its finding is worth. The caller's check, that
    check's own repair, and the contradiction repair all read
    `post_merge_deadline`, and the contradiction repair asks last. In
    agent-glovebox run 35527611393 the check left it 66s of a 120s floor, so a
    merge that had dropped one parent's whole file shipped unrepaired and the
    self-review refused the resolution over it.

    So the clock asks what the repair is owed BEFORE it hands the check a
    deadline. `one_sided_takes` is `ls-tree` over the index and the two parents,
    with no model and no record, so asking costs nothing and a run with no take
    hands the check the whole budget exactly as before. A run WITH one pays for
    it: the check's ceiling drops by `CONTRADICTION_RESERVE_SECONDS`, and an
    over-run says so in the log line below rather than blaming the command."""
    takes = step.one_sided_takes()
    reserve = CONTRADICTION_RESERVE_SECONDS if takes else 0.0
    if takes:
        print(
            f"::notice::holding {reserve:.0f}s of the post-merge budget for the "
            f"repair pass over {len(takes)} one-sided take(s): "
            f"{', '.join(sorted(takes))}. The caller's check runs under a ceiling "
            "lower by that much."
        )
    step.post_merge_finding = run(
        untrusted_head=untrusted_head(),
        repair=step.repair_post_merge_once,
        head_sha=step.checked_out_head,
        base_sha=step.merge_base_side,
        deadline=step.post_merge_deadline() - reserve,
        commit=step.commit_the_merge,
    )
    # AFTER the post-merge check, not before: its repair rewrites the merged tree
    # and re-runs the hooks, so a report taken earlier names lines that have moved
    # and misses the ones the repair itself wrote. LAST of the content passes, so
    # these numbers index the tree the commit takes.
    step.report_lines_from_neither_side()
    step.report_a_contradictory_merge()
    # AFTER both reports, because it reads their findings, and against the FULL
    # deadline: the reserve above is what it spends, and holding it is the only
    # reason this call is not the one that starves.
    step.repair_contradictions_once()


def _skip_the_repair(repair_budget: float) -> None:
    """Say that the budget left cannot pay for a repair pass AND its re-check."""
    print(
        f"::notice::no repair pass over this merged tree: the post-merge budget "
        f"leaves {max(repair_budget, 0.0):.0f}s for one once its re-check is "
        f"reserved, and a pass needs {REPAIR_FLOOR_SECONDS:.0f}s. The check's own "
        "finding stands."
    )
    sys.stdout.flush()


def run(
    *,
    untrusted_head: bool,
    repair: Callable[[Path, float], bool] | None = None,
    head_sha: str = "",
    base_sha: str = "",
    deadline: float | None = None,
    prior: str | None = None,
    commit: Callable[[], None],
) -> str | None:
    """Run the caller's check over the merged tree, and RETURN what it finds.

    Empty when the check passed, None when it ran nowhere. Nothing it reports
    refuses: a check that wrote has its write reverted, and one that reached no
    verdict is a finding that says so. A FORK head runs none: the command is a script that
    head's manifest defines, and the resolve job holds every model credential.
    An unset command runs `_DEFAULT_CHECK`, which only parses the merged files.
    ``repair`` is one bounded model pass over the merged tree: given the check's
    report and the seconds it may spend, it returns whether a pass ran, and this
    re-runs the check over what the pass wrote, only when the budget can pay for
    that too.

    ``deadline`` is the absolute `time.monotonic` instant every invocation in ONE
    resolve shares. A resolve calls this twice at top level — here, then again over
    what the self-review fixer wrote — so stamping a deadline inside each call
    hands the second one the whole budget again, and the pair can spend twice what
    `auto-resolve.yaml` charges. Omitting it starts a fresh budget, which is right
    only for a lone call. ``prior`` is what that earlier invocation found over the
    tree the fixer has since rewritten, as this function returned it: a run that
    cannot read the rewrite reports it through `_unread`."""
    if untrusted_head:
        return None
    # `configured_argv`, the one answer to "how does a caller's command split":
    # a bare `shlex.split` raises on an input whose quoting does not close, and
    # this line runs after the model has resolved every shard, so the raise ends
    # the step with a traceback instead of the refusal `_read_the_tree` words.
    configured = configured_argv(os.environ.get("AUTO_RESOLVE_POST_MERGE_CHECK", ""))
    argv = configured or _DEFAULT_CHECK
    named = shlex.join(argv) if configured else _DEFAULT_NAME
    if deadline is None:
        deadline = new_budget()
    # A budget the earlier invocations already spent buys this one a run it can only
    # kill, over a check that said nothing about the merge. `_left` floors at
    # 0.001s, never at zero.
    if deadline <= time.monotonic():
        return _unread(named, prior)
    # Twice at most: the check, then the check again over what one repair pass
    # wrote. A LOOP rather than a second call site, so both attempts meet the same
    # three verdict gates below — a re-run reached past them is a check whose
    # second invocation stages a file every confinement and lint check already ran.
    checked: subprocess.CompletedProcess | None = None
    for attempt in range(2):
        # INVARIANT — the check reads a merge COMMIT whose index equals HEAD. It may
        # read `git status`, `HEAD` or `HEAD^2`, and a staged merge answers each as
        # the pull request's head with the whole base delta uncommitted. COMMIT also
        # folds what the repair pass staged into that commit before the re-check.
        commit()
        before = _tree_state()
        snapshot = _snapshot_index()
        started = time.monotonic()
        try:
            done = _read_the_tree(argv, _left(deadline))
        except subprocess.TimeoutExpired as overran:
            # BEFORE the finding, because `commit_the_merge` runs next: a formatter
            # or generator killed at the bound has already staged what it wrote, and
            # returning here would push those bytes past every confinement and lint
            # check unreverted.
            _revert_a_write(named, snapshot, before)
            # The one path that would otherwise quote nothing the check printed. What
            # it reached before the kill is what says WHERE it hung.
            print(_partial_output(overran), end="")
            sys.stdout.flush()
            # Only a FIRST attempt leaves this merge unread. A second one has a
            # verdict already, and `_overran` would throw that verdict away.
            if checked is not None:
                return _unverified_repair(named, checked)
            return _unread(named, prior)
        _revert_a_write(named, snapshot, before, done)
        # ASKED ONLY once the command has already failed to find something, so the
        # guard can never pre-empt a check that would have run — and only on a read
        # with no verdict yet: a rewrite that deleted the script must not erase one.
        first_read = checked is None and prior is None
        if (
            first_read
            and done.returncode == _NOT_FOUND
            and (absent := _absent_script(argv))
        ):
            print(
                f"::notice::the post-merge check `{named}` names `{absent}`, which "
                "the merged tree does not contain — both parents fork from before "
                "that script landed, so this branch has no check configured."
            )
            return None
        if never_produced_a_verdict(done):
            if checked is not None:
                return _unverified_repair(named, checked, rerun=done)
            return _unread(named, prior, done)
        if done.returncode == 0:
            return ""
        # This check is the one reader that sees the merge as a PROGRAM, so its red
        # is usually a file git text-merged into something that does not run. The
        # repair pass fixes exactly that class.
        if attempt or repair is None:
            break
        checked = done
        # What a pass may spend, less what this attempt took: the re-check runs the
        # same command over the same tree, so its own duration is the best estimate
        # of the re-run it owes.
        repair_budget = _left(deadline) - (time.monotonic() - started)
        if repair_budget < REPAIR_FLOOR_SECONDS:
            _skip_the_repair(repair_budget)
            break
        if not repair(_report_of(done), repair_budget):
            break
    # The default check already compares each file with both parents, and a parent
    # re-run reads a tree that is not a merge, so attribution has nothing to add.
    if not configured:
        return _finding(
            f"a file the merge brought in no longer parses (`{named}` exited "
            f"{done.returncode})",
            "a file the merge brought in no longer parses, although a parent's copy "
            "of it does. This repository names no `post-merge-check-command`, so "
            "the resolver only parsed the merged files and ran none of them, and the "
            "one repair pass could not correct what it found.",
            done,
        )
    if owners := _owners_of_the_failure(
        argv, head_sha, base_sha, deadline, done.stdout + done.stderr
    ):
        owned = " and ".join(owners)
        return _finding(
            f"`{named}` already fails on {owned}, so the merge is not the cause",
            f"the merged tree does not pass this repository's post-merge check "
            f"(`{named}`), and neither does {owned}, with no merge involved. Fix it "
            f"on {owned}.",
            done,
        )
    return _finding(
        "the merged tree fails the caller's post-merge check "
        f"(`{named}` exited {done.returncode})",
        f"the merged tree does not pass this repository's post-merge check "
        f"(`{named}`). A merge that keeps both sides' definition of one name raises "
        "no conflict, so this check is the only thing that reads the merge as a "
        "program, and the one repair pass could not correct what it found.",
        done,
    )


def _finding(
    warning: str,
    comment: str,
    done: subprocess.CompletedProcess,
    headline: str = "and something in the merged tree still needs your attention",
) -> str:
    """The note `land` publishes, and the job-log warning that names it now.

    The warning is what a reader of THIS job sees; the return value is what survives
    the job boundary. `report_block` fences and truncates the check's own output, so
    a report that quotes a fence cannot end the comment early."""
    print(f"::warning::{warning}")
    sys.stdout.flush()
    report = report_block(done.stdout + done.stderr)
    return (
        f"⚠️ **Auto-resolve pushed this resolution, {headline}** — {comment} The "
        "conflict is resolved; this finding is not, and the pull request's own "
        "checks will report it too." + (f"\n\n{report}" if report else "") + "\n"
    )


def _partial_output(overran: subprocess.TimeoutExpired) -> str:
    """What the killed check printed before the bound.

    `run_bounded` drains the killed group's pipes onto the exception, and it runs
    every command as text, so both halves are text or absent."""
    return f"{overran.stdout or ''}{overran.stderr or ''}"


def _unverified_repair(
    named: str,
    done: subprocess.CompletedProcess,
    rerun: subprocess.CompletedProcess | None = None,
) -> str:
    """The FIRST attempt's verdict, when the re-check of the repair did not finish:
    the budget ran out, or RERUN reached no verdict.

    INVARIANT: a repair pass never erases the finding it was given. The pass has
    already rewritten the merged tree and nothing read the rewrite, so this verdict
    is the only account of the merge this resolve holds — `_overran` would replace
    it with "nothing read this merge as a program", which is false and tells the
    author their tree is unjudged (agent-glovebox#6567).
    """
    if rerun is None:
        why, stopped = "the budget ran out", "ran out of time"
        remedy = f" Raise {_BUDGET_ENV} if this command needs longer."
    else:
        why = stopped = f"exited {rerun.returncode} without a verdict"
        remedy = ""
    return _finding(
        f"the merged tree failed the caller's post-merge check (`{named}` exited "
        f"{done.returncode}), and the re-check of the repair pass's rewrite {why}",
        f"the merged tree does not pass this repository's post-merge check "
        f"(`{named}`). One repair pass then rewrote the tree, and `{named}` "
        f"{stopped} before it could read what that pass wrote — so the report below "
        "judges the tree as it stood BEFORE the rewrite, and nothing judged the "
        f"rewrite itself.{remedy}",
        done,
    )


def _unread(
    named: str, prior: str | None, died: subprocess.CompletedProcess | None = None
) -> str:
    """What to publish when this invocation did not read the merged tree to the end:
    it ran out of time, or DIED without a verdict. PRIOR is what an earlier
    invocation returned, so it decides which statement is true."""
    if prior:
        return _prior_stands(named, prior)
    if prior is not None:
        return _passed_before(named, died)
    return _overran(named) if died is None else _no_verdict(named, died)


def _passed_before(named: str, died: subprocess.CompletedProcess | None) -> str:
    """An earlier version of the merge passed the check, and a later pass rewrote
    the tree. `_overran` would say nothing read this merge, which is false."""
    print(
        f"::warning::the caller's post-merge check (`{named}`) passed an earlier "
        "version of this merge and did not finish over the final version"
    )
    sys.stdout.flush()
    if died is None:
        why = "ran out of time"
        remedy = f" Raise `{_BUDGET_ENV}` if this command needs longer."
        report = ""
    else:
        why = f"exited {died.returncode} without a verdict"
        remedy = ""
        report = report_block(died.stdout + died.stderr)
    return (
        "⚠️ **Auto-resolve pushed this resolution, and its post-merge check did not "
        f"read the final version to the end** — an earlier version of this merge "
        f"passed `{named}`. A later pass then rewrote the merged tree, and the check "
        f"{why} on the rewrite. The conflict is resolved, and this pull request's own "
        f"checks report what the check would have found.{remedy}"
        + (f"\n\n{report}" if report else "")
        + "\n"
    )


def _prior_stands(named: str, prior: str) -> str:
    """PRIOR, when this invocation could not read the tree a pass has rewritten.

    INVARIANT — a repair pass never erases the verdict it was given. This is
    `_unverified_repair` one caller out: a fixer rewrote the merged tree and the
    check that judged it before the rewrite is the only account of this merge the
    resolve holds. `_overran` would replace it with "nothing read this merge as a
    program", which is false (agent-glovebox#6567).
    """
    print(
        f"::warning::the caller's post-merge check (`{named}`) reached no verdict "
        "over the repaired tree, so what it found BEFORE the repair stands"
    )
    sys.stdout.flush()
    return prior


def _overran(named: str) -> str:
    """A check that outlived its budget: a finding, never a refusal.

    Refusing would throw away a resolution the model has already been billed for,
    over a check that said nothing about the merge. The resolution lands on the
    pull request's own head, so the pull request's checks run this same command
    with the whole job to themselves and report whatever it would have found."""
    budget = _budget_seconds()
    print(
        f"::warning::the caller's post-merge check (`{named}`) did not finish, so "
        "the merged tree went unchecked here"
    )
    sys.stdout.flush()
    return (
        "⚠️ **Auto-resolve pushed this resolution without running the post-merge "
        f"check to completion** — `{named}` ran out of time, so nothing read this "
        f"merge as a program. Its ceiling is {budget:g}s (`{_BUDGET_ENV}`). Every "
        "invocation in one resolve shares that ceiling, and the resolve job's own "
        "remaining wall clock caps it. The conflict is resolved, and this pull "
        "request's own checks report what the check would have found. Raise that "
        "budget if this command needs longer.\n"
    )


#: Paths one refusal names before it counts the rest. A check that regenerates a
#: vendored tree can change hundreds, and the first few say which command wrote.
_WRITTEN_PATHS_NAMED = 10


def _written_paths(before: TreeState, after: TreeState) -> list[str]:
    """The paths BEFORE and AFTER disagree about, as `git` spells them.

    The refusal above is the only record of what a writing check did, and without
    these a reader has the command's name and nothing else: the run's log carries
    no before/after state, so nobody can find the writer without reproducing the
    whole merge (agent-glovebox#5616). Status lines answer first because they
    carry the path directly; the index answers the case the status letter hides,
    where a path already reading `M ` is written a second time.
    """
    status = [
        line[3:] for line in _new_lines(before.untracked, after.untracked) if line[3:]
    ]
    staged = [
        line.split("\t", 1)[1]
        for line in _new_lines(before.index, after.index)
        if "\t" in line
    ]
    return sorted({*status, *staged})


def _new_lines(before: str, after: str) -> list[str]:
    """AFTER's lines that BEFORE does not hold."""
    seen = set(before.splitlines())
    return [line for line in after.splitlines() if line not in seen]


def _describe_written(paths: list[str]) -> str:
    """PATHS as one sentence, or the empty string when the state moved in a way
    no path names — a worktree edit that changed no status letter and no index
    entry, which is a check that rewrote a file it also restored."""
    if not paths:
        return ""
    named = ", ".join(f"`{path}`" for path in paths[:_WRITTEN_PATHS_NAMED])
    rest = len(paths) - _WRITTEN_PATHS_NAMED
    return f" It wrote: {named}{f', and {rest} more' if rest > 0 else ''}."


def _snapshot_index() -> str | None:
    """A tree of the current index, or None when it cannot be snapshotted.

    `git write-tree` refuses an unmerged index. The staging pipeline that calls
    this module guarantees a conflict-free one before it does, so the None arm is
    a defensive fallback, never the ordinary path: `_revert_a_write` refuses
    outright there instead of reverting into a tree it cannot verify.
    """
    done = git_result("write-tree")
    return done.stdout.strip() if done.returncode == 0 else None


def _revert_a_write(
    named: str,
    snapshot: str | None,
    before: TreeState,
    done: subprocess.CompletedProcess | None = None,
) -> None:
    """Put every path the check wrote back to what it held before the check ran.

    Every confinement, generated-artifact and lint check ran BEFORE this, so a
    file the check leaves standing would reach the bundle judged by none of them.
    A test can write into the repository it runs in — the check RUNS the caller's
    tests — so a write is not evidence the check found nothing worth reporting,
    and discarding the resolution over it threw away a correct one to save
    nobody (agent-glovebox#6031). SNAPSHOT is a tree of the index the instant
    before the check ran, so this reverts only the paths the check itself
    touched: a path outside that set keeps whatever state — staged or not — it
    already carried. DONE carries the check's own output, for the refusal on the
    one path that still refuses.
    """
    after = _tree_state()
    if after == before:
        return
    paths = _written_paths(before, after)
    wrote = _describe_written(paths)
    if snapshot is None:
        # No verified-clean state to revert TO, so this cannot rule out that the
        # write reached the resolution some other way. Refuse rather than guess.
        fail(
            f"the post-merge check MODIFIED the tree it was asked to read (`{named}`)"
            f"{wrote}",
            f"the merged tree was not checked: `{named}` CHANGED the tree instead "
            f"of reading it, and every confinement and lint check had already run."
            f"{wrote} Point `post-merge-check-command` at a command that only "
            "reports — one that formats or regenerates belongs in "
            "`pre-pass-command`.",
            resolver_fault=True,
            report=report_block(done.stdout + done.stderr) if done else "",
        )
    print(
        f"::warning::the post-merge check (`{named}`) modified the tree; reverted "
        f"before the merge commit took it.{wrote}"
    )
    sys.stdout.flush()
    for path in paths:
        if git_status("cat-file", "-e", f"{snapshot}:{path}") == 0:
            git("checkout", snapshot, "--", path)
            continue
        # SNAPSHOT never held this path: the check created it whole, so there is
        # nothing to restore it TO — only to remove, from the index and worktree
        # alike, however the check left it (added, or merely written).
        git("rm", "-q", "-f", "-r", "--ignore-unmatch", "--cached", "--", path)
        target = bound_repo() / path
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        else:
            target.unlink(missing_ok=True)


def _no_verdict(named: str, done: subprocess.CompletedProcess) -> str:
    """A check that never reached a verdict: a finding, never a refusal.

    `_overran`'s trade, for the same reason. The check said nothing about the
    merge, and the pull request's own checks run the same command over the pushed
    tree. A refusal threw away a resolution the model was billed for, and left the
    head unmarked, so the next scan billed the model again for it. The report is
    quoted, never classified: it can be a real break the check found before it
    died (agent-glovebox#6044) or only its own setup failing, such as a download
    that answered 504.
    """
    return _finding(
        f"the caller's post-merge check (`{named}`) exited {done.returncode} "
        "without reaching a verdict, so the merged tree went unchecked here",
        f"`{named}` exited {done.returncode}: a missing tool or module, a failed "
        "download or install, or a signal that killed it. So nothing here judged "
        "the merged tree. If the report below names a fault in the merged tree, "
        "that fault is real. If it shows only setup steps that failed, fix the "
        "check's provisioning.",
        done,
        headline="but its post-merge check reached no verdict",
    )


def _report_of(done: subprocess.CompletedProcess) -> Path:
    """The check's own output, on disk, for the repair pass to fix FOR."""
    handle, name = tempfile.mkstemp()
    os.close(handle)
    report = Path(name)
    report.write_text(done.stdout + done.stderr, encoding="utf-8")
    return report
