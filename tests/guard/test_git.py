"""J213: the git pack. Real throwaway repositories (a main checkout and a linked worktree); git is run by the
tests to build them, never by the guard, which reads the checkout's files.

Ported from the old guard's git cases, plus: push or merge to the default branch, `gh pr merge` and the API
routes that merge, and a merge, pull or rebase into a checkout with uncommitted tracked changes.
"""

import os
import subprocess
import time

import pytest

from shapa.guard import engine, event as ev, gitstate
from shapa.guard.facts import Budget


def run(cwd, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_CONFIG_SYSTEM": "/dev/null"}
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


@pytest.fixture
def world(tmp_path, guard_world):
    repo = tmp_path / "repo"
    (repo / "plain").mkdir(parents=True)
    (repo / "cfg").mkdir()
    run(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("alpha")
    (repo / "plain" / "b.txt").write_text("beta")
    (repo / "cfg" / "app.toml").write_text("x = 1")
    run(repo, "add", "a.txt", "plain/b.txt", "cfg/app.toml")
    run(repo, "commit", "-q", "-m", "first")
    run(repo, "branch", "feature")
    run(repo, "worktree", "add", "-q", str(tmp_path / "topic"), "-b", "topic")
    (repo / "cfg" / ".env").write_text("SECRET=1")
    (tmp_path / "outside").mkdir()
    for path in (repo, tmp_path / "topic"):
        run(path, "update-index", "--refresh")
    return {**guard_world, "root": repo, "topic": tmp_path / "topic", "outside": tmp_path / "outside"}


def sh(world, command, cwd="root"):
    command = (command.replace("@H@", str(world["home"])).replace("@O@", str(world["outside"]))
               .replace("@R@", str(world["root"])))
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(world[cwd])}
    return engine.decide(ev.normalize("claude", payload))


def cases(world, denied=(), allowed=(), cwd="root"):
    wrong = [f"allowed: {c}" for c in denied if sh(world, c, cwd).verdict != ev.DENY]
    wrong += [f"denied: {c} -> {sh(world, c, cwd).reason}" for c in allowed if sh(world, c, cwd).verdict != ev.ALLOW]
    assert not wrong, "\n".join(wrong)


def test_destructive_git_is_denied_however_it_is_spelled(world):
    cases(world, denied=[
        "git reset --hard", "git reset --hard HEAD~1", "git reset --har", "git -c color.ui=false reset --hard",
        "git -C . clean -fd", "/usr/bin/git reset --hard", "command git reset --hard", "env X=1 git reset --hard",
        "printf safe;git reset --hard", "printf safe\ngit reset --hard", "git reset \\\n--hard", "bash -lc 'git reset --hard'",
        "2>/dev/null git reset --hard", "git clean -fd", "git clean -f", "git clean -x -f", "git clean -i", "git clean",
        "git branch -D feature", "git branch -d -f feature", "git branch -df feature", "git branch --delete --force feature",
        "git checkout .", "git checkout -- .", "git checkout HEAD -- .", "git restore .", "git restore --source=HEAD .",
        "git restore -W .", "git restore --staged --worktree .", "git restore :/", "git checkout -f", "git checkout --force feature",
        "git switch -f feature", "git switch --discard-changes feature", "git checkout -f -b x",
        "git credential fill", "git credential get",
    ], allowed=[
        "git status", "git diff", "git log --oneline -n 5", "git commit -m 'document --no-verify flag'",
        "git commit --no-verify -m fix", "git clean -ndf", "git clean --dry-run", "git clean -n",
        "printf '%s' 'DROP TABLE example; git reset --hard'", "printf '%s' ';' 'git reset --hard'",
        "git reset --hard --help", "git reset HEAD~1", "git reset --soft HEAD~1", "git reset --mixed", "git branch -a",
        "git branch --list", "git branch newbranch", "git branch -d merged", "git branch", "git stash", "git stash list",
        "git worktree list", "git add a.txt plain/b.txt", "git restore --staged a.txt", "git restore a.txt",
        "git checkout topic -- a.txt", "git checkout -b x", "git switch -c y", "git remote -v", "git fetch", "git gc",
        "git config --get user.name", "git config user.name someone", "git config --local user.email a@example.com",
        "git clone https://example.com/x.git local-name", "git init", "git init sub", "git add plain", "git tag v1",
    ])


def test_force_push_and_push_to_the_default_branch_are_denied(world):
    cases(world, denied=[
        "git push --force", "git push --force-with-lease", "git push -f origin topic", "git push origin +topic:topic",
        "git push --mirror", "git push origin +main:main", "git push --force-if-includes origin topic",
        "git push origin main", "git push origin HEAD:main", "git push origin HEAD:refs/heads/main",
        "git push -u origin main", "git push origin feature:main", "git push origin :main", "git push --delete origin main",
        "git push -d origin main", "git push --all", "git push --all origin", "git push", "git push origin",
        "git push origin HEAD", "git push origin 'refs/heads/*:refs/heads/*'", "git push origin refs/heads/main",
        "git push origin topic main", "git push --tags origin main", "git push origin $BRANCH", "git push origin `echo main`",
        "git push --repo=origin main", "git push -o ci.skip origin main", "git push --push-option x origin main",
    ], allowed=[
        "git push origin topic", "git push -u origin topic", "git push origin feature", "git push origin topic:topic",
        "git push origin feature:feature", "git push --tags", "git push --tags origin", "git push origin v1",
        "git push --delete origin feature", "git push origin :feature", "git push --dry-run origin topic",
        "git push -o ci.skip origin topic", "git push --push-option x origin topic",
    ])


def test_push_from_a_feature_branch_follows_the_branch_the_checkout_is_on(world):
    cases(world, cwd="topic", denied=[
        "git push origin main", "git checkout main && git push", "git switch main && git push origin HEAD",
        "git checkout main; git push origin", "git checkout main && git merge topic", "git switch main && git merge topic",
        "git checkout - && git push", "git checkout $B && git push", "git checkout $B && git merge topic",
        "git checkout master && git push", "git checkout -B main && git push", "git checkout main -- . && echo",
    ], allowed=[
        "git push", "git push origin", "git push origin HEAD", "git push -u origin topic", "git push origin HEAD:topic",
        "git checkout feature && git push", "git checkout -b new && git push -u origin new",
        "git switch -c new && git push origin HEAD", "git checkout main -- a.txt && git push",
        "git merge main", "git merge --no-ff feature", "git pull --ff-only", "git pull origin main",
    ])


def test_merge_into_the_default_branch_is_denied(world):
    cases(world, denied=[
        "git merge topic", "git merge --no-ff topic", "git merge --squash feature", "git merge -m 'x' topic",
        "git pull origin topic", "git pull . topic", "git pull origin feature main", "git pull $REMOTE $BR",
        "git branch -f main HEAD~1", "git branch -M topic main", "git branch --force main feature",
        "git update-ref refs/heads/main HEAD~1", "git update-ref main HEAD~1", "git merge-base --is-ancestor a b && git merge topic",
    ], allowed=[
        "git merge --abort", "git merge --continue", "git merge --quit", "git pull", "git pull --ff-only",
        "git pull origin main", "git pull --rebase origin main", "git pull origin refs/heads/main",
        "git branch -f feature HEAD~1", "git branch -M feature other", "git update-ref refs/heads/feature HEAD~1",
        "git merge-base HEAD feature", "git fetch origin main",
    ])


def test_the_default_branch_is_what_a_remote_head_names_as_well_as_main_and_master(world):
    refs = world["root"] / ".git" / "refs" / "remotes" / "origin"
    refs.mkdir(parents=True)
    (refs / "HEAD").write_text("ref: refs/remotes/origin/trunk\n")
    run(world["root"], "branch", "trunk")
    cases(world, denied=["git push origin trunk", "git push origin HEAD:refs/heads/trunk", "git branch -f trunk HEAD"],
          allowed=["git push origin feature", "git branch -f feature HEAD"])
    run(world["root"], "checkout", "-q", "trunk")
    cases(world, denied=["git push", "git merge feature"], allowed=["git fetch"])


def test_gh_pr_merge_and_the_api_routes_that_merge_are_denied(world):
    cases(world, denied=[
        "gh pr merge 39", "gh pr merge --squash", "gh -R o/r pr merge 1", "gh pr merge 1 --auto", "env X=1 gh pr merge 1",
        "gh api -X PUT repos/o/r/pulls/39/merge", "gh api repos/o/r/pulls/39/merge --method PUT",
        "gh api --method POST repos/o/r/merges -f base=main -f head=x",
        "gh api graphql -f query='mutation { mergePullRequest(input:{pullRequestId:1}) { clientMutationId } }'",
        "gh api graphql -f query='mutation { enablePullRequestAutoMerge(input:{pullRequestId:1}) { clientMutationId } }'",
        "gh alias set m 'pr merge'", "gh alias import file.yml", "gh extension install owner/gh-x", "bash -c 'gh pr merge 1'",
    ], allowed=[
        "gh pr create --title x --body y", "gh pr view 39", "gh pr checks", "gh pr list", "gh pr diff 39",
        "gh api repos/o/r/pulls/39", "gh issue list", "gh pr comment 39 --body ok", "gh pr ready 39", "gh auth status",
        "gh repo view", "gh run list", "gh alias list",
    ])


def test_a_pull_merge_or_rebase_into_a_dirty_checkout_is_denied(world):
    topic = world["topic"]
    cases(world, cwd="topic", allowed=["git merge main", "git rebase main", "git pull --ff-only", "git cherry-pick feature",
                                       "git revert --no-edit HEAD"])
    (topic / "a.txt").write_text("alpha, edited")
    cases(world, cwd="topic", denied=[
        "git merge main", "git rebase main", "git pull --ff-only", "git pull", "git cherry-pick feature", "git revert HEAD",
        "git am p.mbox", "git -C . merge main", "git merge --no-ff feature",
    ], allowed=[
        "git merge --abort", "git rebase --abort", "git rebase --continue", "git rebase --skip", "git cherry-pick --abort",
        "git cherry-pick --continue", "git am --abort", "git status", "git diff", "git add a.txt", "git commit -am x --help",
        "git fetch", "git stash",
    ])


def test_a_deleted_tracked_file_and_a_touched_one_count_as_changed_but_an_untracked_file_does_not(world):
    topic = world["topic"]
    (topic / "untracked.txt").write_text("new")
    assert sh(world, "git merge main", "topic").verdict == ev.ALLOW
    os.utime(topic / "a.txt", (1_700_000_000, 1_700_000_000))
    assert sh(world, "git merge main", "topic").verdict == ev.DENY
    run(topic, "update-index", "--refresh")
    assert sh(world, "git merge main", "topic").verdict == ev.ALLOW
    (topic / "plain" / "b.txt").unlink()
    decision = sh(world, "git merge main", "topic")
    assert decision.verdict == ev.DENY and decision.rule == "git.dirty-tree"
    assert "uncommitted changes" in decision.reason


def test_a_checkout_the_reader_does_not_understand_is_unknown_never_clean(world):
    topic = world["topic"]
    budget = Budget(2.0)
    checkout = gitstate.find(topic)
    assert gitstate.dirty(checkout, budget) == "clean"
    index = checkout.gitdir / "index"
    good = index.read_bytes()
    index.write_bytes(good[:20])
    assert gitstate.dirty(checkout, budget) == "unknown"
    index.write_bytes(b"XXXX" + good[4:])
    assert gitstate.dirty(checkout, budget) == "unknown"
    index.write_bytes(good[:4] + (9).to_bytes(4, "big") + good[8:])
    assert gitstate.dirty(checkout, budget) == "unknown"
    index.write_bytes(good)
    assert sh(world, "git merge main", "topic").verdict == ev.ALLOW
    index.write_bytes(good[:20])
    decision = sh(world, "git merge main", "topic")
    assert decision.verdict == ev.DENY and "cannot be checked" in decision.reason


def test_the_index_reader_agrees_with_git_across_versions_and_flags(world):
    topic = world["topic"]
    budget = Budget(2.0)
    checkout = gitstate.find(topic)
    run(topic, "update-index", "--index-version", "4")
    assert gitstate.dirty(checkout, budget) == "clean"
    (topic / "plain" / "b.txt").write_text("beta, edited")
    assert gitstate.dirty(checkout, budget) == "dirty"
    run(topic, "update-index", "--skip-worktree", "plain/b.txt")
    assert gitstate.dirty(checkout, budget) == "clean"
    run(topic, "update-index", "--no-skip-worktree", "plain/b.txt")
    run(topic, "checkout", "-q", "--", "plain/b.txt")
    run(topic, "update-index", "--refresh")
    assert gitstate.dirty(checkout, budget) == "clean"
    run(topic, "update-index", "--split-index")
    assert gitstate.dirty(checkout, budget) == "unknown"


def test_git_never_runs_a_program_from_the_checkouts_own_configuration(world, tmp_path):
    marker = tmp_path / "ran"
    config = world["topic"].joinpath(".git")
    gitdir = (config.read_text().split("gitdir:")[1].strip())
    with open(os.path.join(gitdir, "config.worktree"), "w") as handle:
        handle.write(f"[core]\n\tfsmonitor = touch {marker}\n")
    with open(os.path.join(world["root"], ".git", "config"), "a") as handle:
        handle.write(f"[filter \"x\"]\n\tclean = touch {marker}\n")
    (world["topic"] / "a.txt").write_text("changed")
    sh(world, "git merge main", "topic")
    time.sleep(0.05)
    assert not marker.exists()


def test_a_git_command_that_writes_outside_the_workspace_is_denied(world):
    cases(world, denied=[
        "git -C @O@ commit -m fix", "git --git-dir=@O@/.git commit -m fix", "git --git-dir @O@/.git add .",
        "git worktree add -b other @O@/new main", "git worktree add @O@/new2", "git worktree move a @O@/b",
        "git clone https://example.com/x.git @O@/evil", "git clone --depth 1 https://example.com/x.git @O@/evil2",
        "git clone -b main --depth 1 https://example.com/x.git @O@/e3", "git init @O@/x", "git init -b main @O@/y",
        "git archive -o @O@/x.tar HEAD", "git archive --output=@O@/x.tar HEAD", "git apply --directory=@O@ p.diff",
        "git diff --output=@O@/x", "git log --output=@O@/y", "git format-patch -o @O@ HEAD~1", "git bundle create @O@/b HEAD",
        "git mv a.txt @O@/a.txt", "git checkout-index --prefix=@O@/ -a", "git fast-export --export-marks=@O@/m HEAD",
        "git submodule add https://example.com/x.git @O@/sub", "GIT_DIR=@O@/.git git commit --allow-empty -m x",
        "git -C @O@ add -A", "git -C @O@ restore a", "git -C @O@ reset", "git -C @O@ stash", "git clone --separate-git-dir @O@/g https://example.com/x.git here",
        "git config --global user.name x", "git config --system user.name x", "git config --file @O@/cfg user.name x",
        "git config -f @O@/cfg user.name x", "git --work-tree=@O@ checkout feature",
    ], allowed=[
        "git -C @O@ status", "git -C @O@ clean -ndf", "git -C @O@ branch -a", "git -C @O@ worktree list", "git -C @O@ stash list",
        "git -C @O@ log --oneline", "git --git-dir=@O@/.git status", "GIT_DIR=@O@/.git git status",
        "git worktree add .worktrees/x -b x", "git archive -o out.tar HEAD", "git apply --directory=plain p.diff",
        "git clone https://example.com/x.git local-name", "git clone --depth 1 https://example.com/x.git here",
        "git init sub", "git mv a.txt c.txt", "git config --global --get user.name", "git config --global --list",
        "git -C @R@ status", "git -C @H@ status", "git diff --output=out.diff", "git bundle create b.bundle HEAD",
    ])


def test_configuration_that_runs_a_program_is_denied(world):
    cases(world, denied=[
        "git -c core.pager='sh -c x' log", "git -c alias.x='!rm -rf x' x", "git config core.hooksPath hooks",
        "git config alias.x '!rm'", "git config core.editor vim", "git -c core.sshCommand=x fetch",
        "git -c core.fsmonitor=x status", "git -c credential.helper='!x' fetch", "git -c diff.external=x diff",
        "git -c filter.x.clean=x add a.txt", "git config filter.x.smudge x", "git config diff.x.textconv x",
        "git config merge.x.driver x", "git config --local sequence.editor x", "git -c $KEY=1 status", "git config $KEY x",
        "GIT_SSH_COMMAND='x' git fetch", "GIT_EXTERNAL_DIFF=x git diff", "GIT_PAGER=x git log", "git --exec-path=. status",
        "git config --add core.pager x", "git -c url.x.insteadOf=y fetch", "git config include.path ../x",
    ], allowed=[
        "git -c color.ui=false log", "git -c user.name=x commit -m y", "git -c core.autocrlf=false status",
        "git config user.name x", "git config --get core.pager", "git config --list", "git config pull.rebase true",
        "git config --unset user.name", "git config --get-regexp 'alias.*'", "git --no-pager log", "git -p log",
    ])


def test_a_bulk_add_or_commit_all_is_denied_where_a_secret_file_would_be_staged(world):
    cases(world, denied=[
        "git add .", "git add -A", "git add --all", "git add -u", "git add", "git commit -am wip", "git commit -a -m wip",
        "git commit --all -m wip", "git -C cfg add .", "git add -f cfg/.env", "git add cfg/.env", "git show HEAD:cfg/.env",
        "git diff -- cfg/.env", "git log -p -- cfg/.env", "git checkout HEAD -- cfg/.env", "git restore cfg/.env",
        "git stash push -- cfg/.env", "git commit -- cfg/.env", "git rm cfg/.env", "git mv cfg/.env x",
        "git archive --add-file=cfg/.env -o out.tar HEAD", "git archive --add-file cfg/.env HEAD", "git grep -f cfg/.env x",
        "git grep --file=cfg/.env x", "git grep -fcfg/.env x", "git diff --no-index --output=cfg/.env a b",
        "git log --output=cfg/.env", "git archive --add-file=$X HEAD", "git grep -f $F x", "git grep --untracked x",
        "git grep --no-index x", "git grep --no-index -e x -- cfg", "git cat-file -p HEAD:cfg/.env",
    ], allowed=[
        "git add a.txt", "git add plain", "git add plain/b.txt cfg/app.toml", "git commit -m 'fix a thing'", "git commit -m fix",
        "git status", "git diff", "git log -p", "git grep -n x", "git grep x -- plain", "git archive --prefix=pre/ -o out.tar HEAD",
        "git archive --format=tar HEAD", "git diff --no-index plain plain", "git show --stat HEAD", "git log --format=%H",
        "git -C plain add .", "git -C plain commit -am x",
    ])


def test_git_in_or_above_the_token_directory_could_read_the_device_token(world):
    cases(world, denied=[
        "cd @H@/.shapa && git grep --no-index x", "git -C @H@/.shapa grep --no-index x", "git -C @H@/.shapa log",
        "git diff --no-index out @H@/.shapa/", "git diff --no-index --stat=1 out ~/.shapa", "cd @H@ && git diff --no-index Projects .shapa",
        "git grep --no-index -e . -- @H@/.shapa", "cd @H@ && git grep --no-index x", "git -C @H@ grep --no-index x",
        "git diff --no-index out @H@/.shapa/remote.token",
    ], allowed=[
        "git -C @H@ status", "cd @H@ && git status", "git diff --no-index a b", "git diff --no-index @H@/.shapa/remote.json out/x",
        "git -C @R@ grep -n x",
    ])


def test_an_unknown_verb_or_a_verb_built_by_expansion(world):
    cases(world, denied=["git $VERB", "git -C $DIR status", "git ${V} push", "git --git-dir=$G status"],
          allowed=["git version", "git help commit", "git --version", "git status --help", "git push --help"])


def test_an_alias_in_a_configuration_file_stands_for_a_command_that_cannot_be_read(world):
    with open(world["root"] / ".git" / "config", "a") as handle:
        handle.write("[alias]\n\tpm = !gh pr merge\n\tst = status\n")
    cases(world, denied=["git pm 1", "git st", "git PM"], allowed=["git status", "git log", "git version"])


def test_configuration_from_the_environment_or_a_push_setting_is_refused(world):
    cases(world, denied=[
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.sshCommand GIT_CONFIG_VALUE_0=x git fetch",
        "export GIT_CONFIG_PARAMETERS=x; git status", "GIT_CONFIG_GLOBAL=x git status",
        "git -c push.default=matching push", "git -c remote.origin.push=refs/heads/x:refs/heads/main push origin",
        "git config remote.origin.push 'refs/heads/*:refs/heads/*'", "git config push.default matching",
        "git send-pack origin main", "git checkout -- ./*", "git checkout -- *",
        "gh pr m 1", "gh pr mer 1", "gh api graphql --input q.json", "gh api graphql -f query=@q.gql",
    ], allowed=["git -c user.name=x log", "git send-pack --help", "gh pr view 1"])
