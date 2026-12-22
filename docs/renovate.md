# Dependency updates (Renovate)

A self-hosted Renovate updates the dependencies in this repository:

- Python lockfiles
- Docker images
- GitHub Actions
- pre-commit hooks
- `uv`
- the Python patch version
- Kubernetes tools

Neither the Mend-hosted app nor Dependabot opens them. Dependabot alerts stay
on as a vulnerability source only.

| What | Where |
| --- | --- |
| Runner and review gate (one job each) | [.github/workflows/chore-renovate.yml](../.github/workflows/chore-renovate.yml) |
| Repository configuration | [.renovaterc.jsonc](../.renovaterc.jsonc) |
| Admin configuration (`allowedCommands`, `platformCommit`) | [.github/renovate/global-config.json5](../.github/renovate/global-config.json5) |
| Lockfile re-resolution post-upgrade task | [.github/renovate/resync_lockfiles.py](../.github/renovate/resync_lockfiles.py) |
| Review gate script (drafts go ready) | [.github/renovate/review_gate.py](../.github/renovate/review_gate.py) |
| Who reviews them | [CODEOWNERS](../.github/CODEOWNERS), last block |
| Who merges them | [mergify.yml](../.github/mergify.yml) |

Renovate runs as the GitHub App `osparc-simcore-renovate[bot]`. That App signs
its commits and runs `make reqs` as a post-upgrade task, which the hosted
Renovate cannot do. Do not push a fixup commit under another author. CI waits
for approval before running a commit it did not sign, and Renovate stops
touching a branch that someone else wrote last. Mergify's merge commits are the
exception (`gitIgnoredAuthors`, see below).

The `renovate` job runs:

- nightly at 02:17 UTC;
- on a push to `master` that changes a file Renovate manages (the paths of the
  last CODEOWNERS block) or its configuration, so the other open Renovate pull
  requests are rebased right after a merge;
- when a person edits the Dependency Dashboard or ticks the rebase box of a
  Renovate pull request;
- on demand (*Run workflow*, job `renovate`).

The `review-gate` job runs every 15 minutes and does not run Renovate. New
Renovate pull requests get the current milestone from
[chore-labeler.yml](../.github/workflows/chore-labeler.yml), like every other
pull request.

## Update policies

- **Security fixes skip the throttling.** `osvVulnerabilityAlerts` and the
  Dependabot alerts open the pull request on the next run. It needs no
  Dependency Dashboard approval and waits for no cool-down. It gets the
  `security` label and `🤖-renovate-fast-lane`, so a security fix whose checks pass
  merges through the fast lane (see below) whatever the version jump.
  `vulnerabilityFixStrategy: "highest"` makes it propose the
  newest release, not the lowest one that fixes the vulnerability. A branch then
  cannot offer two versions of the same package.
- **Regular updates are throttled.** Two new pull requests per hour, four open
  at a time. The Dependency Dashboard holds the rest. It is also where you tick
  Docker image majors and the monthly `lockFileMaintenance` runs; majors of
  Python packages, GitHub Actions and `uv` arrive as regular pull requests.
- **Cool-downs.** 14 days on Python lockfiles, GitHub Actions, pre-commit
  hooks, `uv`, and Kubernetes tools (Helm charts and tools installed with
  mise). Docker image updates and the Python patch bumps have none; for the
  latter, Docker Hub gives the `python` tags no release date, so the wait
  could never end. Security fixes skip the cool-down.
- **A release inside its cool-down gets no branch and no pull request.**
  `prCreation: "not-pending"` holds the update back while
  `renovate/stability-days` is pending, so it waits on the Dashboard under
  *Pending Status Checks* without taking one of the four open slots. Once the
  release has aged, the next run creates the branch and opens the pull request;
  ticking the entry on the Dashboard does it early.
  That hold ends after `prNotPendingHours` since the last commit on the branch.
  Every package rule with a cool-down sets it to 400 h, more than 14 days,
  because it is the only guard on a branch that already exists: the branch
  worker refuses to *create* a branch on a cool-down, and a branch retargeted at
  a newer release that is too young is held by nothing else. At the 25 h default
  such a pull request opened well inside its cool-down. Updates without a
  cool-down keep the 25 h default: CI does not run on a push to a `renovate/`
  branch, so such a branch has no check and stays pending until the hold ends.
  Once `renovate/stability-days` has passed, the timeout no longer applies: a
  branch held by another pending check waits until that check finishes or the
  update is ticked on the Dashboard. A failing
  `renovate/artifacts` check forces one open regardless, cool-down included (see
  [From pull request to merge](#from-pull-request-to-merge)).
- **pre-commit hooks.** Renovate ships its `pre-commit` manager disabled; the
  repository enables it, so the `rev:` of every hook of
  [.pre-commit-config.yaml](../.pre-commit-config.yaml) moves under the same
  cool-down and the same code owners as the rest. A `rev:` is independent of
  the ruff that a `requirements/_tools.txt` lockfile pins. No CI job runs the
  hooks, so no hook bump takes the fast lane, patches included: each one waits
  for a code-owner review. The lychee hook also repeats its version as
  `LYCHEE_VERSION=` in its arguments; both move in the same pull request.
- **One PR per dependency.** A pip-compile package gets a single PR that moves
  its pin in every `requirements/` directory at once (the resync post-upgrade
  task propagates it). No PRs grouped per directory or per area. The
  exceptions move a family in one PR (majors on their own branch): the
  `opentelemetry-*` packages, which ship in two coordinated release trains that
  pin each other (`renovate/opentelemetry`); the AWS SDK (`boto3`, `botocore`,
  `s3transfer`, `aioboto3`, `aiobotocore`) with its stubs (`renovate/boto`); the
  other type stubs (`types-*`, `*-stubs`, `renovate/type-stubs`); and the
  `pytest-*` plugins (`renovate/pytest-plugins`). Security pull
  requests are never grouped: Renovate's `vulnerabilityAlerts` default resets
  the group name, so a vulnerable package gets its own immediate PR.

## From pull request to merge

How each kind of pull request reaches `master`:

<!-- markdownlint-disable MD013 -->
```mermaid
flowchart TD
    human["Human PR"]
    fast["Renovate: patch, pin,<br/>digest except hooks,<br/>Python minor, security fix<br/>(🤖-renovate-fast-lane)"]
    other["Renovate: major,<br/>non-Python minor"]
    gate{"review gate, every 15 min:<br/>checks of the draft"}
    ready["ready: GitHub requests<br/>the code owners"]
    held["ready, 🙋-needs-takeover,<br/>one owner assigned"]
    fastq["renovate-fast queue:<br/>checks only"]
    defq["default queue: 2 approvals,<br/>one by a code owner, checks"]
    merge["Mergify merges master in,<br/>CI runs again, squash-merge"]

    human -- "opened or marked ready" --> defq
    fast -- "draft" --> gate
    other -- "draft" --> gate
    gate -- "passed" --> ready
    gate -- "failing for 3 h" --> held
    held -- "fixed, reviewed" --> defq
    ready -- "fast-lane label" --> fastq
    ready -- "other Renovate PRs" --> defq
    fastq --> merge
    defq --> merge
```
<!-- markdownlint-enable MD013 -->

Every commit runs CI Build Test. Chore Rerun Flaky Jobs retries the failed jobs
of a run once, when it is the first attempt on a pull request from a fork, a
Renovate pull request (drafts included) or `master`, 1 to 3 jobs failed, and
none of them is linting or a typecheck. A human pull request from this
repository is retried by hand:

```mermaid
flowchart LR
    commit["new commit"]
    ci["CI Build Test"]
    pass["checks pass"]
    flaky{"eligible for<br/>a retry?"}
    rerun["Chore Rerun Flaky Jobs:<br/>reruns failed jobs once"]
    fail["checks fail"]

    commit --> ci
    ci -- "passed" --> pass
    ci -- "failed" --> flaky
    flaky -- "yes" --> rerun
    rerun --> ci
    flaky -- "no" --> fail
```

Renovate never merges. `automerge` stays `false`. Mergify merges its pull
requests, either reviewed or through a fast lane, and reviewers are requested
only after the checks have finished:

1. Renovate opens every pull request as a draft (`draftPR`), so GitHub does not
   auto-request the code owners up front — security pull requests included.
2. The `review-gate` job polls the drafts every 15 minutes. Once all
   checks of the head commit are done, it marks the pull request ready — and the
   ready transition makes GitHub request the code owners itself:
   - **all passed, `🤖-renovate-fast-lane` label** (patch, pin and digest bumps
     other than pre-commit hooks, Python minors, and every security fix): the
     `renovate-fast` Mergify queue
     merges it without waiting for that review — the request goes out, nothing
     blocks on it. GitHub does not let anyone withdraw a code-owner request, so
     it stays until the merge;
   - **all passed, no label** (majors, other minors, pre-commit hooks): the
     requested code-owner review is what the pull request then waits for;
   - **failing**: nothing for 3 h so Renovate can push its own fix. If the last
     commit is still failing, the pull request loses `🤖-renovate-fast-lane` and
     gets `🙋-needs-takeover`, one of its owners is assigned, it is marked ready
     (which requests the code owners), and a warning comment lists the failing
     checks, names the assignee and says how to take the update over. From then
     on it goes through the reviewed path. See
     [When a pull request needs a person](#when-a-pull-request-needs-a-person).

   The gate leaves a draft alone while a requested review is still missing, while
   any reviewer has requested changes, or while it carries `🤖-do-not-merge`. A
   change request stops holding it only once the same reviewer approves or the
   request is dismissed, as for Mergify's `#changes-requested-reviews-by`.
   Requested changes hold it because the `renovate-fast` queue does not check for
   them. An approval or a comment on a draft does not hold it:
   GitHub requests reviewers only when a pull request leaves draft, so otherwise
   it would stay a draft with nobody asked to review it.

   The gate also comments the lockfile pins a pull request moved besides the
   dependency of its title, each with the file or package that carried the new
   version, and updates that comment on later runs instead of adding one: a
   "patch" bump rewrites dozens of lockfiles and the title names one package.
   It changes no label and no ready state.
3. The reviewed path merges once Mergify's conditions match: the branch is
   up to date with `master` (the ruleset marks the checks *strict*), reviewers
   approve twice, request no changes, leave no thread open, and a code owner
   approves. For the files Renovate writes, the owners are the people in
   the last block of `.github/CODEOWNERS`. They own *only* version manifests:
   `**/requirements/**`, Dockerfiles, `docker-compose*.yml`,
   `.pre-commit-config.yaml`, `.python-version`, `k8s/.mise.toml`,
   `scripts/makefiles/k8s.mk`, `charts/ops-local/**`, `services/helmfile*`,
   and the Actions pinned under `.github/workflows/**`. One
   dependency bump rewrites dozens of directories at once, so leaving those files
   to the per-service rules would make every security fix wait on six or seven
   reviewers.

Add the `🤖-do-not-merge` label to hold a pull request back, from either lane.
Remove it to let the pull request go; a fast-lane pull request then merges
without waiting for a review. On the reviewed path, anyone else may
still approve, and their review counts toward the two approvals, but it does not
clear the code-owner gate.

How the fast lane gets past the review requirement:

- Mergify copies the rules of the `master` rulesets into the conditions of every
  queue, including the *master-branch-reviews* rule (two approvals, a code
  owner, threads resolved). Being on that ruleset's bypass list only changes what
  GitHub lets Mergify do, not what Mergify waits for. The `renovate-fast` queue
  therefore sets `branch_protection_injection_mode: none`;
- `none` also drops the required checks of the *master branch* ruleset. Instead
  of a copy of the ruleset's list, the queue requires that no check of another
  app than Mergify is pending or failed (`-check-pending~=^@(?!mergify/)`,
  same for `check-failure` except `renovate/artifacts`, see below) and that
  `system-tests` passed. Any other failing check therefore keeps a pull request
  out of the fast lane. The `system-tests` condition keeps the pull request
  waiting until CI has reported on the commit Mergify adds; renaming that job
  stalls the fast lane;
- the fast lane only takes a pull request Renovate wrote alone: Renovate opened
  it, and every commit is authored by Renovate or Mergify and verified by
  GitHub (`renovate_only` in `mergify.yml`). A commit pushed by anyone else
  sends the pull request to the default queue, which waits for reviews; so
  does the label on a human pull request;
- Renovate applies the `🤖-renovate-fast-lane` label. It replaces
  `🤖-automerge`, which no Mergify rule reads anymore.

To fix a failing Renovate pull request, see
[Fixing a failing Renovate pull request](#fixing-a-failing-renovate-pull-request).

A failing `renovate/artifacts` check on its own is not a reason to act. Renovate
compiles every lockfile of a branch on its own, and a lockfile that takes its own
parent layer as a `--constraint` fails whenever Renovate reaches it while that
parent still pins the old version: `Because you require redis==7.4.0 and
redis==7.4.1`. The order the files are compiled in comes out of the file scan, so
the failure lands on whichever lockfile is reached too early, and the resync
post-upgrade task re-resolves the whole tree after it. What the check cannot tell
apart from that false alarm is a resync that could not propagate a pin, which
leaves `renovate-resync-report.md` in the pull request — and
`test_no_lockfile_resync_left_behind` of `tests/environment-setup` fails on that
file, which is what keeps a real resync failure out of the fast lane.

A resync also moves packages the title does not name, and those moves are forced
rather than free. uv takes the pins of a lockfile consumed through `--constraint`
as requirements, and `master` does not agree on one version per package: one
commit pinned `psutil` at 6.0.0, 6.1.0, 7.0.0 and 7.2.2 in 33 lockfiles. Because
the regeneration is constraint-sources-first, every directory pinned below its
constraint source moves up to the version that source carries. Metadata forces
the rest: `redis` 7.4.1 falls outside `kombu` 5.6.2's `redis` extra (`<6.5`), so
`kombu` goes to 5.7.0, which requires `amqp>=5.4.2`. Nothing else moves — one
`--upgrade-package` request in `packages/service-library/requirements` changed
that one package.

The size of such a diff is the distance the branch lags: resyncing
`redis==7.4.1` at the commit #10001 branched from rewrote 41 lockfiles and 28
packages, and the same command on a `master` that had converged moved 2. The
moves are normally the right ones — the lagging lockfile is the stale one — so
what breaks is repository code coupled to the older version, like a test
importing a private `psutil` type that 7.2 removed. The gate's checks decide
whether such a pull request merges; the moved pins are commented, not blocked.

Moves in the other direction are not wanted, and a successful resolve does not
mean one did not happen. uv also reads the lockfile it is about to overwrite as
a source of version preferences, so an `--upgrade-package dnspython==2.9.2` in a
directory whose `--constraint` source still pinned 2.9.0 did not fail: it
dropped the extra that pulls `email-validator` in and backtracked what stood
above it. In the two lockfiles of #10099 it took `fastapi` from 0.162.0 to
0.110.3, `starlette` from 1.6.0 to 0.37.2 and `fastapi-pagination` from 0.16.1
to 0.15.16. The resync now compares every managed lockfile against the
merge-base with the base branch (`RENOVATE_RESYNC_BASE_REF` names another ref)
and writes the same report the unresolvable-directory case writes, which puts
those downgrades under `test_no_lockfile_resync_left_behind` too. Where no
base ref is reachable it warns instead, since a shallow clone is not evidence
of a rollback.

A directory that resolves at nothing gets the `MAX_UNBLOCK_ROUNDS` fallback
instead: uv names the pin in its way, the first round lets that package rise no
higher than another lockfile here pins it, and the round after frees it. That is
the one path on which the resync can reach a version nobody chose, so it is
capped; the resync of #10001 needed no round at all.

## Keeping a pull request up to date

GitHub's *Update branch* button is disabled. Two tools update a Renovate branch:

- **Renovate** rebuilds every branch that is behind `master` or conflicts with
  it on each run (`rebaseWhen` resolves to `behind-base-branch` because the
  ruleset requires up-to-date branches). It redoes the update and the resync task
  on top of `master`, so overlapping pins are regenerated, not merged as text.
  It skips a branch that has a commit by anyone other than itself or Mergify;
  tick the rebase box of the pull request to have it start over;
- **Mergify** tests one pull request at a time on its own branch. When the queue
  conditions match, it merges `master` into the branch, waits for the checks of
  that commit, and squash-merges. That is a plain git merge: two pull requests
  that move the same pins without a textual conflict are not regenerated, and no
  check re-runs pip-compile, so CI only catches pins that fail to install.

A pull request that waits for reviews is only updated by Renovate's runs. The
push trigger of the `renovate` job makes that happen within minutes of every
dependency merge.

## When a pull request needs a person

A Renovate pull request needs someone when it carries `🙋-needs-takeover`: its
checks have been failing for 3 h on the last commit and Renovate did not fix
them. The review gate adds the label, assigns one owner, and marks the pull
request ready. What to do with it is in
[Fixing a failing Renovate pull request](#fixing-a-failing-renovate-pull-request).

To list them:
[is:pr is:open label:"🙋-needs-takeover"](https://github.com/ITISFoundation/osparc-simcore/issues?q=is%3Apr+is%3Aopen+label%3A%22%F0%9F%99%8B-needs-takeover%22).

The assignee comes from `TAKEOVER_ASSIGNEES` in the `review-gate` job, picked by
the pull request number, so one pull request keeps its owner and consecutive
ones walk the list. That person owns it until the pull request merges, closes,
or goes green on its own. A test keeps that list equal to the owners of the last
[CODEOWNERS](../.github/CODEOWNERS) block.

The gate removes the label and its assignee once the checks of a ready pull
request are green again, which is what a Renovate rebase onto a `master`
carrying the fix produces. Only the assignee it added goes: `osparc-shared`,
which Renovate assigns to every pull request, stays. It adds nothing back:
`🤖-renovate-fast-lane` is a label a person puts on.

Two states that are *not* a takeover:

- a green pull request waiting for a code-owner review needs a review, not a
  fix;
- `🤖-do-not-merge` is a person holding a pull request back, and theirs to
  remove.

## Fixing a failing Renovate pull request

Do not push to a `renovate/*` branch: Renovate makes no further commits to a
branch someone else committed to, so the lockfiles stop resyncing and the branch
stops following `master`. Instead:

1. **Flaky failure**: tick the rebase box in the pull request description;
   Renovate recreates the branch and CI runs again.
2. **The new version breaks something**: fix the cause on `master` in a pull
   request of your own (code that needs the new API, a constraint in
   `requirements/constraints.txt`, the Renovate configuration). Once it merges,
   Renovate regenerates its branch on top of it.
3. **The update needs code changes in the same commit**: take the branch over.
   GitHub cannot point an existing pull request at another repository, and a
   push from a fork lands in that fork, so carry the branch content over
   yourself:

   ```bash
   git fetch https://github.com/ITISFoundation/osparc-simcore.git renovate/<branch>
   git push -u origin FETCH_HEAD:chore/<name>
   ```

   The push prints a link that opens the comparison with `master`. Open your
   pull request there and fill `.github/PULL_REQUEST_TEMPLATE.md` like any
   hand-written pull request, with the takeover in the `## Goal` sentence and
   `## Related issue/s` reading `replaces #<number> (Renovate's release notes
   are there)`. Reference those notes instead of pasting them: a copied
   description truncates at platform limits. The title keeps Renovate's, appends
   `(taken over from #<number>)`, and carries the `⬆️` gitmoji. [PR
   #10037](https://github.com/ITISFoundation/osparc-simcore/pull/10037) is an
   example. Then close Renovate's with a comment `replaced by #<number>`: the
   reference is the traceable link, and it reads as a handover. Bring the fix
   along with the update, because closing hands the update over: Renovate
   matches a pull request by branch name and title, and takes a closed one
   whose title names a single version to mean the version is unwanted, so it
   does not propose it again. This is also the option when the fix is only
   correct with the new version, like dropping a `# type: ignore` the new
   version made unused — on
   `master` that fails the type check of the version still pinned there.
4. **The version cannot be used for now**: close the pull request, or exclude
   the version in `.renovaterc.jsonc` (`allowedVersions`, `ignoreDeps`).

A pull request the review gate held lost `🤖-renovate-fast-lane`. The reviewed
path does not need it: the pull request merges once its checks pass and two
reviewers approve. Re-adding it sends the pull request through the fast lane
again.

## Adding something new for Renovate to manage

Add it to the last block of `.github/CODEOWNERS` too, whether it is a new
lockfile directory or a new file that holds a version pin. Otherwise GitHub asks
the owners of every service the pull request touches, or nobody at all, and the
pull request stalls.
