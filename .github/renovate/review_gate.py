#!/usr/bin/env -S uv run --script --no-project
# /// script
# requires-python = ">=3.14"
# dependencies = [] # stdlib-only on purpose: the gate runs every 15 minutes and reads the
#                   # API through gh, so it has nothing to install
# ///
# ruff: noqa: T201  # what the poll decided is reported on stdout, which the Actions run keeps as its log
"""Review gate for Renovate drafts, run by the review-gate job of
.github/workflows/chore-renovate.yml every 15 minutes.

GitHub requests the code owners when a pull request stops being a draft, and Renovate
opens all of them as drafts (draftPR in .renovaterc.jsonc), so no review would ever get
requested on its own:

- checks all passed with 🤖-renovate-fast-lane: marked ready, and the renovate-fast
  Mergify queue merges on the checks alone;
- checks all passed without that label: marked ready, so the code-owner review is what
  the pull request waits for;
- checks failed: 🤖-renovate-fast-lane removed and 🙋-needs-takeover added, one owner of
  TAKEOVER_ASSIGNEES assigned, marked ready and a comment naming the failing checks and
  the commands to take the update over, but only after FAIL_COOLDOWN_HOURS on the last
  commit so that Renovate can push its own fix first;
- 🙋-needs-takeover and its assignee removed from a ready pull request whose checks are
  green again;
- a draft is left alone while a requested review is still missing, while any reviewer has
  requested changes, or while it carries 🤖-do-not-merge. An approval or a
  comment on a draft does not hold it: GitHub requests reviewers only when a pull request
  leaves draft, so otherwise it would stay a draft with nobody asked to review it;
- every draft gets the pins its diff moved besides the dependency of its title
  commented, each with what carried the new version, edited in place on later runs.

`renovate/artifacts` is not part of the fail decision: it reports a lockfile the
post-upgrade resync settles, and docs/renovate.md explains why it fails at all. A check
Renovate reports itself does not decide that a pull request needs a human either:
`renovate/stability-days` is pending while the release is inside its minimumReleaseAge
cool-down, which keeps a green draft a draft but must not hide checks that already fail.
moved_pins parses the `# via` blocks of pip-compile.

Required environment: REPO, BOT, FAIL_COOLDOWN_HOURS, TAKEOVER_ASSIGNEES (the owners a
held pull request is assigned to, one of them per pull request number; a test keeps the
list equal to the CODEOWNERS of the files Renovate writes), plus GH_TOKEN of the Renovate
App (a GitHub App cannot mark a pull request opened by another App ready, so a
github-actions token fails on that call). DRIFT_LIST_LIMIT, 40 by default, caps the
packages the comment lists.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import count
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Annotated, Final, Literal

if TYPE_CHECKING:
    # documentation metadata only, and `annotated-types` is not a dependency of this
    # script: `from __future__ import annotations` keeps these annotations from ever
    # being evaluated at runtime
    from annotated_types import doc

DRIFT_MARKER: Final[
    Annotated[
        str,
        doc(
            "First line of the moved-packages comment; the next poll finds its comment by it and updates that one"
            " instead of adding another"
        ),
    ]
] = "<!-- renovate-drift-summary -->"

DO_NOT_MERGE_LABEL: Final[
    Annotated[
        str,
        doc(
            "A person holds a pull request back with it. Mergify stops queueing it and the gate stops"
            " touching its ready state, so a draft carrying it stays a draft"
        ),
    ]
] = "🤖-do-not-merge"

FAST_LANE_LABEL: Final[
    Annotated[str, doc("Label of the pull requests the renovate-fast Mergify queue merges without reviews")]
] = "🤖-renovate-fast-lane"

TAKEOVER_LABEL: Final[
    Annotated[
        str,
        doc(
            "Label of the pull requests whose checks kept failing and that wait for a person, so the"
            " state can be listed. No Mergify condition reads it: 🤖-do-not-merge stays the label that"
            " holds a merge back"
        ),
    ]
] = "🙋-needs-takeover"

ARTIFACT_CHECK: Final[
    Annotated[
        str,
        doc(
            "Report of one lockfile's compile, which fails while the layer it takes as --constraint still pins the"
            " old version; .github/renovate/resync_lockfiles.py re-resolves the tree after it, so it is advisory"
            " here and the [sys] environment setup tests are what gate it"
        ),
    ]
] = "renovate/artifacts"

RENOVATE_CHECK: Final[
    Annotated[
        re.Pattern[str],
        doc(
            "A check Renovate reports itself, `renovate/stability-days` above all, which stays pending while the"
            " release is inside its minimumReleaseAge cool-down. Renovate settles these on its own, so they never"
            " decide that a pull request needs a human"
        ),
    ]
] = re.compile(r"^renovate/")

_HEADLINE_VERSION: Final[
    Annotated[
        re.Pattern[str],
        doc(
            'The version the title names, "Update dependency redis to v7.4.1 [Renovate]" -> 7.4.1. Any other'
            " wording yields nothing, and then that package shows up in the list as well"
        ),
    ]
] = re.compile(r".* to v{1,}([0-9][^ ]*) ")

_PIN: Final[
    Annotated[
        re.Pattern[str],
        doc(
            "A lockfile pin. It can only start at column 1, so the hunk of another file cannot match it, and"
            " extras (`uvicorn[standard]==1.2`) name the same package"
        ),
    ]
] = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]+\])?==([A-Za-z0-9._+!-]+)")

_REFERENCE: Final[
    Annotated[re.Pattern[str], doc("A `# via` entry that names a consumed file instead of a package")]
] = re.compile(r"^-{1,2}(?:constraint|requirement|[cr])(?:[ \t=]|$)")

_COMMENT_PAGE_SIZE: Final[Annotated[int, doc("issues/comments returns at most 100 comments per page")]] = 100

_FIXING_DOCS: Final[
    Annotated[
        str,
        doc("Where a reviewer is pointed to for taking over or closing a failing pull request"),
    ]
] = "docs/renovate.md#fixing-a-failing-renovate-pull-request"


def gh(*args: str) -> subprocess.CompletedProcess[str]:
    """Runs gh. The App token comes from GH_TOKEN in the environment"""
    return subprocess.run(  # noqa: S603
        ["gh", *args],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
    )


def gh_json(*args: str) -> object:
    """The JSON gh writes for a read call"""
    return json.loads(gh(*args).stdout or "null")


@dataclass(frozen=True, slots=True)
class Check:
    """One check run as `gh pr checks --json name,bucket` reports it"""

    name: str
    bucket: str


# only `failing` and `done` take a draft on to gate_draft
type Verdict = Literal["no-checks", "waiting", "failing", "cooling-down", "done"]


def external_checks(checks: Iterable[Check]) -> list[Check]:
    """The checks not reported by Renovate, which are the ones saying whether a pull
    request needs a human"""
    return [check for check in checks if not RENOVATE_CHECK.match(check.name)]


def decide(checks: Iterable[Check]) -> Verdict:
    """What one poll concludes from a draft's checks: nothing reported yet, checks still
    running, checks failing, kept a draft by the release-age cool-down, or done"""
    reported = tuple(checks)
    if not reported:
        return "no-checks"
    external = external_checks(reported)
    if any(check.bucket == "pending" for check in external):
        return "waiting"
    if any(check.bucket == "fail" for check in external):
        return "failing"
    if any(check.bucket == "pending" for check in reported):
        return "cooling-down"
    return "done"


@dataclass(slots=True)
class PullRequest:
    """A draft pull request and everything the gate read about it"""

    number: int
    repo: str
    title: str = ""
    head_branch: str = ""
    labels: tuple[str, ...] = ()
    assignees: tuple[str, ...] = ()
    checks: tuple[Check, ...] = ()

    def api(self, path: str) -> object:
        return gh_json("api", f"repos/{self.repo}/{path}")

    def api_list(self, path: str) -> list:
        """Every item of a list endpoint: `gh api` alone returns only the first page"""
        pages = gh_json("api", "--paginate", "--slurp", f"repos/{self.repo}/{path}")
        assert isinstance(pages, list)
        return [item for page in pages for item in page]

    def held_by_a_person(self) -> bool:
        """Whether a person is handling this draft: a requested review is still missing, any
        reviewer has requested changes, or it carries 🤖-do-not-merge. A change request
        stops holding it only once the same reviewer approves or the request is dismissed,
        as for Mergify's #changes-requested-reviews-by.

        Requested changes hold it because the renovate-fast Mergify queue does not check for
        them, and submitting them removes the reviewer from the requested ones. An approval
        or a comment does not hold it: GitHub requests reviewers only when a pull request
        leaves draft, so otherwise it would stay a draft with nobody asked to review it"""
        if DO_NOT_MERGE_LABEL in self.labels:
            return True
        requested = self.api(f"pulls/{self.number}/requested_reviewers")
        assert isinstance(requested, dict)
        if len(requested.get("users", [])) + len(requested.get("teams", [])) > 0:
            return True
        reviews = self.api_list(f"pulls/{self.number}/reviews?per_page=100")
        latest_verdicts: dict[str, str] = {}
        for review in reviews:
            # a COMMENTED review leaves the earlier verdict standing; a dismissed one reads DISMISSED
            if review["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
                latest_verdicts[str((review.get("user") or {}).get("login", ""))] = review["state"]
        return "CHANGES_REQUESTED" in latest_verdicts.values()

    def read(self) -> None:
        """Fills in title, head branch, labels, assignees and checks. A pull request with no
        checks reported yet keeps an empty list"""
        info = gh_json(
            "pr", "view", f"{self.number}", "--repo", self.repo, "--json", "labels,assignees,title,headRefName"
        )
        assert isinstance(info, dict)
        self.title = str(info.get("title", ""))
        self.head_branch = str(info.get("headRefName", ""))
        self.labels = tuple(str(label["name"]) for label in info.get("labels", []))
        self.assignees = tuple(str(assignee["login"]) for assignee in info.get("assignees", []))
        try:
            reported = gh_json("pr", "checks", f"{self.number}", "--repo", self.repo, "--json", "name,bucket")
        except subprocess.CalledProcessError:
            reported = []
        assert isinstance(reported, list)
        self.checks = tuple(Check(name=c["name"], bucket=c["bucket"]) for c in reported if c["name"] != ARTIFACT_CHECK)

    def age_hours(self) -> int:
        """Hours since the last commit of its head, whole hours rounded down"""
        head = gh_json("pr", "view", f"{self.number}", "--repo", self.repo, "--json", "headRefOid")
        assert isinstance(head, dict)
        commit = self.api(f"commits/{head['headRefOid']}")
        assert isinstance(commit, dict)
        committed = datetime.fromisoformat(str(commit["commit"]["committer"]["date"])).astimezone(UTC)
        return max(0, int((datetime.now(UTC) - committed).total_seconds() // 3600))

    def mark_ready(self) -> None:
        gh("pr", "ready", f"{self.number}", "--repo", self.repo)

    def comment(self, body: str) -> None:
        gh("pr", "comment", f"{self.number}", "--repo", self.repo, "--body", body)

    def set_labels(self, *, add: str = "", remove: str = "") -> None:
        args = ["pr", "edit", f"{self.number}", "--repo", self.repo]
        if add:
            args += ["--add-label", add]
        if remove:
            args += ["--remove-label", remove]
        gh(*args)

    def assign(self, login: str) -> None:
        gh("pr", "edit", f"{self.number}", "--repo", self.repo, "--add-assignee", login)

    def unassign(self, logins: Sequence[str]) -> None:
        if logins:
            flags = [flag for login in logins for flag in ("--remove-assignee", login)]
            gh("pr", "edit", f"{self.number}", "--repo", self.repo, *flags)


def rotation_assignees(assignees: Iterable[str], pool: Sequence[str]) -> list[str]:
    """The assignees the rotation put there. Renovate assigns osparc-shared to every pull
    request (assignees in .renovaterc.jsonc) and that one stays"""
    return [login for login in assignees if login in pool]


def takeover_assignee(number: int, assignees: Sequence[str]) -> str:
    """The owner a held pull request gets. The number picks it, so one pull request keeps
    its owner across polls and consecutive ones walk the list"""
    return assignees[number % len(assignees)]


def _normalized(name: str) -> str:
    """PEP 503-normalized name, extras dropped: `uvicorn[standard]` and `Uvicorn` are one package"""
    return re.sub(r"[-_.]+", "-", name).lower()


@dataclass(frozen=True, slots=True)
class _Lockfile:
    """Where the lockfile currently being read sits, which is what makes the paths of its
    `# via` block resolvable"""

    base: str
    own_dir: str

    @classmethod
    def of(cls, lockfile: str) -> _Lockfile:
        """From the lockfile's repository path. `base` is the directory `make reqs` runs in
        and the one the `# via` paths are relative to, which is not the directory holding
        the file"""
        parts = lockfile.split("/")
        return cls(base="/".join(parts[:-2]), own_dir="/".join(parts[:-1]))

    def resolve(self, path: str) -> str:
        parts = [part for part in self.base.split("/") if part]
        for part in path.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                if parts:
                    parts.pop()
            else:
                parts.append(part)
        return "/".join(parts)

    def counted_as(self, path: str) -> tuple[str, str]:
        """The resolved path and why this file carried the new version: a file of another
        requirements directory is the constraint the resolve had to honour, the directory's
        own layer is weaker evidence"""
        full = self.resolve(path)
        if not full:
            return "", ""
        kind = "own" if str(PurePosixPath(full).parent) == self.own_dir else "outside"
        return kind, full


@dataclass(slots=True)
class _MovedPins:
    """Everything one pull request diff says about pins that moved, and why

    Only `moved_pins` uses it. A pin moves in dozens of lockfiles of one pull request, so
    each version is kept once per package, and the reasons are counted over the whole pull
    request instead of taken from the first lockfile that mentions one.
    """

    seen: set[str] = field(default_factory=set)
    old: dict[str, list[str]] = field(default_factory=dict)
    new: dict[str, list[str]] = field(default_factory=dict)
    outside: Counter[tuple[str, str]] = field(default_factory=Counter)
    requiring: Counter[tuple[str, str]] = field(default_factory=Counter)
    own: Counter[tuple[str, str]] = field(default_factory=Counter)
    lockfile: _Lockfile | None = None
    pending: str = ""
    in_via_block: bool = False

    def add_reason(self, name: str, entry: str) -> None:
        """Records one entry of a `# via` block: a consumed file, or the package requiring it"""
        entry = entry.rstrip()
        if not entry:
            return
        if _REFERENCE.match(entry):
            assert self.lockfile
            path = re.sub(r"^--?(?:constraint|requirement)[ \t=]*|^-[cr][ \t=]*", "", entry)
            kind, full = self.lockfile.counted_as(path)
            if kind == "own":
                self.own[(name, full)] += 1
            elif kind == "outside":
                self.outside[(name, full)] += 1
            return
        package = re.sub(r"[<>=!~].*$", "", entry)
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", package):
            self.requiring[(name, _normalized(package))] += 1

    def consume(self, line: str) -> None:
        """Reads one line of a pull request diff"""
        if line.startswith("diff --git "):
            self.pending, self.in_via_block = "", False
            return
        if line.startswith("+++ "):
            self.lockfile = _Lockfile.of(_diff_header_path(line))
            self.pending, self.in_via_block = "", False
            return
        side, text = line[:1], line[1:]
        if side not in ("+", " ", "-"):
            return  # a hunk header or another diff line, which cannot carry a lockfile line
        if side == "-":
            self.pending, self.in_via_block = "", False
            self.removed(text)
            return
        if not self.pinned(side, text) and not self.commented(text):
            self.in_via_block = False

    def removed(self, line: str) -> None:
        """Reads a removed pin. Only a package whose pin also appears on the added side of
        the pull request counts as moved"""
        if (pin := _pin_of(line)) is None:
            return
        name, version = pin
        self.seen.add(name)
        olds = self.old.setdefault(name, [])
        if version not in olds:
            olds.append(version)

    def pinned(self, side: str, line: str) -> bool:
        """Reads an added or unchanged pin line. Returns whether the line is one"""
        if (pin := _pin_of(line)) is None:
            return False
        name, version = pin
        # an unchanged pin (a context line) ends the block of the pin above it
        self.pending = name if side == "+" else ""
        self.in_via_block = False
        if side == "+":
            news = self.new.setdefault(name, [])
            if version not in news:
                news.append(version)
        return True

    def commented(self, line: str) -> bool:
        """Reads an entry of the `# via` block under the pin last added. Returns whether the
        line is one"""
        if not self.pending or not re.match(r"[ \t]*#", line):
            return False
        entry = re.sub(r"^[ \t]*#[ \t]*", "", line)
        if re.match(r"via([ \t]|$)", entry):
            if entry := re.sub(r"^via[ \t]*", "", entry):
                self.add_reason(self.pending, entry)
            else:
                # the entries of the block follow on the next lines
                self.in_via_block = True
            return True
        if self.in_via_block:
            self.add_reason(self.pending, entry)
            return True
        return False

    def reason(self, name: str) -> str:
        """What carried the new version: the most frequent candidate of the strongest kind
        that has one, alphabetically first when counts tie"""
        for tally in (self.outside, self.requiring, self.own):
            candidates = [value for (key, value) in tally if key == name]
            if candidates:
                return min(candidates, key=lambda value: (-tally[(name, value)], value))
        return ""

    def lines(self, headline: str = "") -> list[str]:
        """One "<name>: <olds> -> <news>[\\t<reason>]" line per package whose pin moved.
        Left out: a package the diff only adds or only drops, a pin it touches without
        changing it, and the version the title names"""
        listed = []
        for name in sorted(self.seen):
            olds, news = self.old.get(name, []), self.new.get(name, [])
            if not olds or not news or (headline and headline in news):
                continue
            line = f"{name}: {', '.join(olds)} -> {', '.join(news)}"
            if reason := self.reason(name):
                line = f"{line}\t{reason}"
            listed.append(line)
        return listed


def _pin_of(line: str) -> tuple[str, str] | None:
    """The (name, version) of a lockfile pin line, or None if it is not one"""
    match = _PIN.match(line)
    if not match:
        return None
    name, _, version = match.groups()
    return _normalized(name), version.rstrip()


def _diff_header_path(line: str) -> str:
    """The new file of a `+++ b/<path>` line, with the timestamp git may append removed"""
    path = line[len("+++ ") :]
    path = re.sub(r"^[ab]/", "", path)
    return re.sub(r"[ \t].*$", "", path)


def moved_pins(diff: str, headline: str = "") -> list[str]:
    """The packages whose lockfile pin a pull request diff moved, sorted

    Reads the diff of a pull request and returns one line per package, sorted, as
    "<name>: <old>[, <old>...] -> <new>[, <new>...]" plus, after a tab, why a lockfile now
    carries the new version.

    The reason comes from the `# via` block under the moved pin, which names the file that
    constrained it (`-c`/`-r`) or the package requiring it. A file of another requirements
    directory wins over a requiring package, since that file is the constraint the resolve
    had to honour; then a requiring package; then the directory's own layer. Candidates are
    counted over every lockfile of the pull request and the most frequent one of the
    winning kind is reported. The reason is left empty when the diff gives no clue.
    """
    state = _MovedPins()
    for line in diff.splitlines():
        state.consume(line)
    return state.lines(headline)


def headline_version(title: str) -> str:
    """The version the title names: the package of that version is what the pull request is
    about, so it is not drift"""
    if match := _HEADLINE_VERSION.search(title):
        return match.group(1)
    return ""


def listed_pins(lines: Iterable[str]) -> str:
    """The moved pins as a markdown list, each with what carried its new version"""
    entries = []
    for line in lines:
        name, _, reason = line.partition("\t")
        entries.append(f"- `{name}` — via `{reason}`" if reason else f"- `{name}`")
    return "\n".join(entries)


def drift_comment(repo: str, pins: list[str], list_limit: int) -> str:
    """The comment body listing the moved pins, truncated at `list_limit` entries"""
    listed = listed_pins(pins[:list_limit])
    if len(pins) > list_limit:
        listed += f"\n- and {len(pins) - list_limit} more"
    return (
        f"{DRIFT_MARKER}\n\n"
        "> [!NOTE]\n"
        f"> The lockfile resync moved **{len(pins)}** package(s) besides the one this pull request is about:"
        " it regenerates every `requirements/` directory the pin reaches. Each line names the file or the"
        " package that carried the new version. Nothing else moves.\n\n"
        f"{listed}\n\n"
        f"If one of these is what breaks a check, fix its cause on `master` as described in"
        f" https://github.com/{repo}/blob/master/{_FIXING_DOCS}."
    )


def drift_comment_id(pr: PullRequest) -> object:
    """The id of the comment an earlier run left, found by its first line, or None. Paged
    because a pull request the gate held has that comment on an earlier page than the
    drift one"""
    for page in count(1):
        batch = pr.api(f"issues/{pr.number}/comments?per_page={_COMMENT_PAGE_SIZE}&page={page}")
        assert isinstance(batch, list)
        for comment in batch:
            if str(comment["body"]).startswith(DRIFT_MARKER):
                return comment["id"]
        if len(batch) < _COMMENT_PAGE_SIZE:
            return None
    return None


def post_drift_comment(pr: PullRequest, body: str) -> bool:
    """Adds the comment, or edits the one an earlier run left. Whether it wrote anything:
    the body is compared so a pull request whose diff did not change does not get a new
    notification every 15 minutes"""
    existing = drift_comment_id(pr)
    if existing is None:
        pr.comment(body)
        return True
    current = pr.api(f"issues/comments/{existing}")
    assert isinstance(current, dict)
    if current["body"] == body:
        return False
    gh("api", "-X", "PATCH", f"repos/{pr.repo}/issues/comments/{existing}", "-f", f"body={body}")
    return True


def take_over_recipe(repo: str, branch: str) -> str:
    """The commands that carry this pull request's update in one a person opened: the head
    branch content pushed to their fork, and the comparison link the push prints to open a
    pull request from it. A fix cannot always land on `master` first — dropping a
    `# type: ignore` the new version made unused fails the type check of the version
    `master` still pins — and GitHub cannot point a pull request at another repository, so
    the update has to travel with the fix"""
    return (
        "To carry this update in a pull request of your own, take the branch to your fork:\n\n"
        "```bash\n"
        f"git fetch https://github.com/{repo}.git {branch}\n"
        "git push -u origin FETCH_HEAD:chore/<name>\n"
        "```\n\n"
        "The push prints a link that opens the comparison with `master`: open your pull request"
        " there, copy the description of this one across so the changelog and release-note links"
        " come with it, then close this one with a link to yours. Bring the fix with the update,"
        " because closing hands it over: Renovate matches a pull request by branch name and title"
        " and does not propose again a version whose pull request was closed. Committing on this"
        " branch is the smaller change, but Renovate makes no further commits to a branch someone"
        " else committed to, so the lockfiles stop resyncing and it stops following `master`."
    )


def hold_comment(repo: str, branch: str, age_hours: int, failing: list[str], assignee: str) -> str:
    """What a held pull request reports: the checks that failed, who is assigned, and what
    to do. The owner is named without an `@` because the assignment notified them"""
    failed = "\n".join(f"- {name}" for name in failing)
    return (
        "> [!WARNING]\n"
        f"> The checks have been failing for {age_hours} h on the last commit and Renovate did not fix them."
        f" This pull request lost its fast lane, carries {TAKEOVER_LABEL}, and goes through reviews now."
        f" {assignee} is assigned to it.\n\n"
        f"Failing checks:\n\n{failed}\n\n"
        f"{take_over_recipe(repo, branch)}\n\n"
        "Take it over when the fix is only correct together with the new version. Otherwise fix the"
        " cause on `master`, tick the rebase/retry box for a flaky job, or close this pull request to"
        f" decline the version. Other options: https://github.com/{repo}/blob/master/{_FIXING_DOCS}."
        f" The gate takes {TAKEOVER_LABEL} off once the checks are green again; add"
        f" {FAST_LANE_LABEL} back to take the pull request through the fast lane."
    )


def hold_for_review(pr: PullRequest, age_hours: int, failing: list[str], assignees: Sequence[str]) -> None:
    """Holds a pull request that kept failing past the cool-down: out of the fast lane, one
    owner named, ready so it waits for reviews; 🤖-do-not-merge stays a lever only a person
    sets"""
    assignee = takeover_assignee(pr.number, assignees)
    pr.set_labels(
        add=TAKEOVER_LABEL if TAKEOVER_LABEL not in pr.labels else "",
        remove=FAST_LANE_LABEL if FAST_LANE_LABEL in pr.labels else "",
    )
    pr.assign(assignee)
    pr.mark_ready()
    pr.comment(hold_comment(pr.repo, pr.head_branch, age_hours, failing, assignee))


def open_pull_requests(repo: str, bot: str, *, label: str = "") -> list[tuple[int, bool]]:
    """Open pull requests of the bot as (number, isDraft). --author filters server-side;
    GitHub search resolves the bot name to both the "<name>[bot]" and the "app/<name>" form
    the gh CLI reports in .author.login. --limit: the default 30 results would drop pull
    requests once the repository has more open pull requests than that"""
    args = [
        "pr",
        "list",
        "--repo",
        repo,
        "--state",
        "open",
        "--base",
        "master",
        "--limit",
        "200",
        "--author",
        bot,
        "--json",
        "number,isDraft",
    ]
    if label:
        args += ["--label", label]
    pulls = gh_json(*args)
    assert isinstance(pulls, list)
    return [(int(pull["number"]), bool(pull["isDraft"])) for pull in pulls]


def open_drafts(repo: str, bot: str) -> list[int]:
    """The drafts of the bot, which are the pull requests the gate still decides on"""
    return [number for number, is_draft in open_pull_requests(repo, bot) if is_draft]


def clear_taken_over(repo: str, bot: str, takeover_assignees: Sequence[str]) -> None:
    """Takes 🙋-needs-takeover and its assignee off the ready pull requests whose checks are
    green again, the usual outcome of a Renovate rebase onto a master that carries the fix.
    Nothing is added back: 🤖-renovate-fast-lane is a label a person sets"""
    for number, is_draft in open_pull_requests(repo, bot, label=TAKEOVER_LABEL):
        if is_draft:
            # a pull request turned back into a draft is decided again by gate_draft
            continue
        pr = PullRequest(number=number, repo=repo)
        pr.read()
        if TAKEOVER_LABEL not in pr.labels:
            continue
        if decide(pr.checks) != "done":
            continue
        owners = rotation_assignees(pr.assignees, takeover_assignees)
        pr.set_labels(remove=TAKEOVER_LABEL)
        pr.unassign(owners)
        left = f", {', '.join(owners)} unassigned" if owners else ""
        print(f"PR #{pr.number}: checks green again, {TAKEOVER_LABEL} removed{left}")


def gate_draft(
    pr: PullRequest,
    fail_cooldown_hours: int,
    takeover_assignees: Sequence[str],
    drift_list_limit: int,
) -> None:
    """What the poll does with one draft pull request whose checks are all done"""
    if failing := [check.name for check in external_checks(pr.checks) if check.bucket == "fail"]:
        # Renovate pushes fixes itself; request a review only once it stops trying
        age_hours = pr.age_hours()
        if age_hours < fail_cooldown_hours:
            print(f"PR #{pr.number}: failing for {age_hours}h, waiting for Renovate to fix it")
            return
        hold_for_review(pr, age_hours, failing, takeover_assignees)
        print(f"PR #{pr.number}: failing past the cool-down, held and marked ready")
    else:
        pr.mark_ready()
        if FAST_LANE_LABEL in pr.labels:
            print(f"PR #{pr.number}: checks passed, the renovate-fast queue takes it without waiting for reviews")
        else:
            print(f"PR #{pr.number}: checks passed, marked ready for review")

    # last, so a pull request that moved out of the drafts this pass cannot get a second
    # comment before its checks even ran
    pins = moved_pins_from(pr)
    if pins and post_drift_comment(pr, drift_comment(pr.repo, pins, drift_list_limit)):
        print(f"PR #{pr.number}: commented the {len(pins)} packages the resync moved")


def moved_pins_from(pr: PullRequest) -> list[str]:
    """The pins the resync moved on top of the package of the title. The resync commits
    inside Renovate's own run, before the pull request exists, so it cannot say so itself"""
    try:
        diff = gh("pr", "diff", f"{pr.number}", "--repo", pr.repo).stdout
    except subprocess.CalledProcessError:
        print(f"PR #{pr.number}: diff not readable, skipping the moved-packages comment")
        return []
    return moved_pins(diff, headline_version(pr.title))


def run(
    repo: str,
    bot: str,
    fail_cooldown_hours: int,
    takeover_assignees: Sequence[str],
    drift_list_limit: int,
) -> None:
    """One pass over the bot's drafts, then over the labeled pull requests that are green"""
    drafts = open_drafts(repo, bot)
    if not drafts:
        print(f"no draft {bot} pull requests open")
    for number in drafts:
        pr = PullRequest(number=number, repo=repo)
        pr.read()
        if pr.held_by_a_person():
            print(f"PR #{pr.number}: a review is missing or requests changes, or 🤖-do-not-merge holds it")
            continue
        verdict = decide(pr.checks)
        if verdict == "no-checks":
            print(f"PR #{pr.number}: no checks reported yet")
            continue
        if verdict == "waiting":
            print(f"PR #{pr.number}: checks still pending")
            continue
        if verdict == "cooling-down":
            print(f"PR #{pr.number}: checks passed, waiting out the release-age cool-down")
            continue
        gate_draft(pr, fail_cooldown_hours, takeover_assignees, drift_list_limit)
    clear_taken_over(repo, bot, takeover_assignees)


def main() -> int:
    required = ("REPO", "BOT", "FAIL_COOLDOWN_HOURS", "TAKEOVER_ASSIGNEES")
    if missing := [name for name in required if not os.environ.get(name)]:
        print(f"error: missing environment: {' '.join(missing)}", file=sys.stderr)
        return 2
    run(
        repo=os.environ["REPO"],
        bot=os.environ["BOT"],
        fail_cooldown_hours=int(os.environ["FAIL_COOLDOWN_HOURS"]),
        takeover_assignees=os.environ["TAKEOVER_ASSIGNEES"].split(","),
        drift_list_limit=int(os.environ.get("DRIFT_LIST_LIMIT", "40")),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
