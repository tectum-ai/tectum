<!-- Thanks for contributing. CONTRIBUTING.md has the full rules; this is the short form. -->

## What changes

<!-- One change per pull request. What does it do, in a sentence or two? -->

## Why

<!-- The problem it solves. Link the issue: "Fixes #123". -->

## How it was tested

<!-- Commands you ran and what you checked by hand. New behaviour comes with tests. -->

- [ ] `make test` passes (no LAN, no GPU, no database needed)
- [ ] `make test-db` passes, if this touches migrations, grants or the job queue

## Checklist

- [ ] Title is a conventional commit (`feat:`, `fix:`, `docs:`, `chore:`, `refactor:`, `test:`)
- [ ] No secrets, and no real host names, addresses, user names or site names, in code,
      tests, docs or this description (use `*.example` and `192.0.2.0/24`)
- [ ] A module that loses a dependency still starts and reports it in `/health`
- [ ] New network calls have a timeout; new retries have a cap and backoff
- [ ] Docs updated (`README.md`, `docs/`) if behaviour or configuration changed
- [ ] `CHANGELOG.md` has a line under **Unreleased** if users will notice the change
