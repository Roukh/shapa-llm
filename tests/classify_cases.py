"""Records for the classifier's accuracy test (``tests/test_classify.py``): ``(kind, text, expected action or None)``.

``expected`` is the action a careful operator would give the record, or ``None`` when the record has no single action
(too general, or it names several): such a record must stay UNCLEAR. A kind is ``rule``, ``memory``, ``skill`` (text is
``name | description``) or ``workflow`` (text is ``name | checklist``)."""

CASES = [
    # --- build
    ("rule", "Run the typecheck and compile before you touch the bundle; install dependencies from the lockfile", "build"),
    ("rule", "Refactor each module into small functions and keep the implementation of a feature in one file", "build"),
    ("rule", "Never edit the generated artifacts by hand; the toolchain rebuilds them from the code", "build"),
    ("rule", "Pin every package in the lockfile and install dependencies with the frozen flag", "build"),
    ("rule", "Transpile TypeScript with the project compiler, never an ad hoc bundler", "build"),
    ("rule", "Implement a feature in the smallest module that can hold the function", "build"),
    ("memory", "The bundler cache must be cleared after a dependency install changes the lockfile", "build"),
    # --- test
    ("rule", "Write a failing test first, then make the unit tests pass; keep the suite green", "test"),
    ("rule", "Flaky tests are fixed or deleted, never retried; verify the regression with a fixture", "test"),
    ("rule", "Integration tests use real databases, and coverage is checked with pytest", "test"),
    ("rule", "Run vitest and pytest before claiming a fix; an assertion that cannot fail is no test", "test"),
    ("rule", "Verify the behavior with a check that fails before the fix, in a regression test", "test"),
    ("memory", "The test suite takes four minutes; run only the failing tests first", "test"),
    # --- deploy
    ("rule", "Deploy to staging before production and keep a rollback ready", "deploy"),
    ("rule", "Never ship a release from a worktree; publish only from main to production", "deploy"),
    ("rule", "Set Cloudflare secrets with wrangler, never in the environment file; migrate the infrastructure first", "deploy"),
    ("rule", "A rollout to production needs the rollback command in the release notes", "deploy"),
    ("memory", "The staging worker redeploys on every merge and the release goes out at night", "deploy"),
    # --- commit
    ("rule", "Write commit messages with a subject line and a body; squash fixups before the push", "commit"),
    ("rule", "Rebase the branch on main and never merge main into it; tag releases in git", "commit"),
    ("rule", "Never push to main directly; use a branch, and a pull from the remote before the push", "commit"),
    ("memory", "The git history of this repo is squashed on merge, so each commit message matters", "commit"),
    ("rule", "Stage files by name in git; a commit holds one change with a conventional message", "commit"),
    # --- review
    ("rule", "In a review, read the diff first and flag omissions; approve only with evidence", "review"),
    ("rule", "A reviewer leaves comments on the pull request with findings, never a bare approval", "review"),
    ("rule", "Audit the changes for broken callers; use blame to find the author for feedback", "review"),
    ("rule", "Inspect every diff line and critique unsupported claims in the review", "review"),
    # --- research
    ("rule", "Research with primary sources: read the documentation first and cite links", "research"),
    ("rule", "Investigate before asking: search the web and compare the evidence from sources", "research"),
    ("rule", "Browse the docs for the library version in use before you rely on a function", "research"),
    ("memory", "The vendor docs site is slow; fetch the source repository and read the sources instead", "research"),
    # --- write
    ("rule", "Write short sentences and plain words; keep the tone direct and the paragraphs brief", "write"),
    ("rule", "The readme summary is three lines of prose with no marketing copy in the wording", "write"),
    ("rule", "Edit the text for style: cut words, keep each paragraph to one idea", "write"),
    ("rule", "Write documentation in plain prose; a summary opens every document", "write"),
    # --- plan
    ("rule", "Plan the work in small steps and decide the scope before building; list the options", "plan"),
    ("rule", "Break a feature into tasks with priorities; record the approach and strategy in the spec", "plan"),
    ("rule", "Design the architecture with options and a roadmap before any code", "plan"),
    ("rule", "Offer each architecture choice as options; the operator will decide the strategy", "plan"),
    # --- skills and workflows (an active version each)
    ("skill", "tdd | Test-driven development: write failing unit tests, then implement; red green refactor with a suite and coverage", "test"),
    ("skill", "deploy-worker | Deploy the Cloudflare worker with wrangler to production and roll back a release", "deploy"),
    ("skill", "code-review | Review a diff or pull request, leave findings and feedback, approve with evidence", "review"),
    ("skill", "research | Investigate a question against primary sources and docs, compare evidence and capture the findings", "research"),
    ("workflow", "commit-checklist | - [ ] stage files by name in git\n- [ ] write the commit message\n- [ ] push the branch", "commit"),
    ("workflow", "release | - [ ] run the test suite\n- [ ] tag the release in git\n- [ ] publish to production", None),
    # --- no single action: general, thin or mixed
    ("rule", "Always be honest and concise", None),
    ("rule", "Prefer plain words", None),
    ("rule", "Run the tests, then commit and deploy to production", None),
    ("rule", "Review the plan and test the build", None),
    ("rule", "Keep secrets out of the repo", None),
    ("memory", "The operator likes short answers", None),
    ("rule", "Check the docs, then write the summary", None),
    ("rule", "Never use em dashes", None),
    ("rule", "Names are plain words, never ids alone", None),
    ("rule", "Decide with data", None),
    ("rule", "When asked how to improve something, answer concretely", None),
    ("rule", "Ask before pushing; a push needs a go", None),
    ("memory", "The team prefers dark mode", None),
    ("rule", "Test the deploy", None),
    ("rule", "Close every task with a summary", None),
    ("rule", "Do not guess", None),
    ("skill", "frontend-design | Distinctive visual design for new UI and typography choices", None),
    ("skill", "memory | Durable recall and explicit saves of what was decided", None),
    ("rule", "Read the diff before the commit", None),
    ("rule", "deploy deploy deploy production release ship rollout test test test suite", None),
    ("memory", "A reviewer once asked to plan, build and deploy it in one go", None),
]
