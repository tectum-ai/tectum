# Publishing the public repositories

Tectum is developed in a private repository and published as a separate public one. The
same goes for Tectum Loom. **The public repository never receives the private history.**
It gets one squashed commit per release, built from an export of the private `main`, so
nothing that was ever committed and later removed (an address, a hostname, an internal
report) can be recovered from it.

The tool is `scripts/publish-public.sh`. Publishing needs a maintainer with write access
to the public repositories. An agent can prepare and dry-run a release, but it does not
create repositories or push.

## What a release commit is

`scripts/publish-public.sh --repo tectum|tectum-loom` does five things:

1. **Exports** the private ref (default `origin/main`):
   - `tectum` goes through `scripts/public-export.sh`, which leaves out `.reports/`, the
     site cutover plan, site config and sealed secrets, and refuses the tree on any
     private address, site term, dangling link or secret;
   - `tectum-loom` is a `git archive` of the ref without `.reports/`. Loom keeps its
     site configuration in the untracked `loom.yaml`.
2. **Commits** the tree in a new, empty repository in a temporary directory:
   - author and committer are the project account,
     `tectum-ai <ID+tectum-ai@users.noreply.github.com>`;
   - the date is the source commit's date;
   - the message is fixed (`Initial public release`, or `--message` for later releases);
   - local git configuration, hooks and templates are not used.
   Same source + same message means the same commit hash, so the hash a dry run prints is
   exactly the hash a push publishes.
3. **Scans the commit**:
   - `gitleaks` (required);
   - the site terms (`.site-terms`, gitignored, plus `TECTUM_SITE_TERMS`) in file
     contents, file names and the commit's own author and message, reported by number
     and never printed;
   - private IPv4 addresses outside the listed test vectors;
   - paths that must never ship (`.reports/`, `.env`, `loom.yaml`, site config, keys).
4. **Stops** in a dry run (the default), printing the file count and the commit hash.
5. **Pushes**, only with `--push --key DEPLOY_KEY`. Never forced.

The numeric GitHub id in the e-mail comes from `GET /user` with the project's PAT. The
PAT is piped from the vault (`sudo tectum-secret get`) straight into curl's header input,
so it is never in a variable, argument, file or the output. Only the id is cached
(`~/.config/tectum/github-id.tectum-ai`). `--author-id N` skips the lookup.

## First publication

Do this once per repository. A maintainer does it in the GitHub web UI.

1. Create the empty repository under the project organization, with **no** README,
   licence or `.gitignore`; the first push must land on an empty repository.
2. Make a deploy key for that one repository, on the machine that publishes:

   ```sh
   ssh-keygen -t ed25519 -f ~/.ssh/publish-tectum -C "publish tectum"   # one per repository
   ```

   Add the `.pub` under the repository's *Settings → Deploy keys* with **write access**.
   Deploy keys are per repository, so `tectum-loom` needs its own.
   **Never use a personal account key:** the script refuses any key that matches a
   `~/.ssh/id_*` key of the publishing user, or a fingerprint in `PUBLISH_FORBIDDEN_KEYS`.
3. Dry run, read the output, then push the same thing:

   ```sh
   scripts/publish-public.sh --repo tectum                      # prints files + commit
   scripts/publish-public.sh --repo tectum --push --key ~/.ssh/publish-tectum
   ```

   The push re-runs every step and publishes only if the scans pass again. It refuses a
   remote that already has a `main`.
4. On GitHub, tag the commit and write the release notes (*Releases → Draft a new
   release*, tag `v1.0.0` on `main`).

`--remote` overrides the default `git@github.com:tectum-ai/<repo>.git`. ssh is run with
`-F /dev/null`, `IdentitiesOnly=yes` and no agent, so a `Host github.com` entry in
`~/.ssh/config` or a key loaded in an agent can never be used instead of `--key`. The
host key must already be in `~/.ssh/known_hosts`.

## Later releases

Each release is **one new commit on top of the public `main`**, holding the whole new
tree. The private commits in between are never sent.

```sh
scripts/publish-public.sh --repo tectum --update --message "Release v1.1.0" --key ~/.ssh/publish-tectum
scripts/publish-public.sh --repo tectum --update --message "Release v1.1.0" --key ~/.ssh/publish-tectum --push
```

`--update` fetches the public `main` (that's why it needs the key even in a dry run; it
fetches, it never pushes) and commits the new tree with that as its parent. It stops when:

- the tree is unchanged ("nothing to release");
- the public `main` moved while the run was going on (the push would no longer be a
  fast-forward).

Then tag the new commit on GitHub as above.

**Contributions made on GitHub.** The public and private histories are unrelated, so a
pull request can't be merged back as-is. Apply its change to the private repository (as
a patch, crediting the author with a `Co-authored-by:` trailer). It then reaches the
public repository with the next release. If a pull request is merged on GitHub anyway,
the next `--update` builds on top of it, but the release tree is the private export, so
**a change that wasn't ported is reverted** by that release. Port before you release.

## Alternative: a Forgejo push mirror

Forgejo can push a repository to GitHub on its own (*repository Settings → Mirror
settings → Push mirror*), with either an access token or an SSH key that Forgejo
generates. Then add that key on GitHub as the repository's deploy key with write access.

**Never point a push mirror at the private repository.** A mirror pushes every branch,
tag and commit, i.e. the whole private history, which is exactly what this process
exists to keep private.

What does work is a **separate public repository on Forgejo** that only ever receives
release commits:

1. Create `<repo>-public` on Forgejo, empty.
2. Publish to it instead of GitHub:
   `scripts/publish-public.sh --repo tectum --push --remote <forgejo-ssh-url>/tectum-public.git --key <its deploy key>`.
   Later releases use `--update` against it, as above.
3. Give `tectum-public` a push mirror to `github.com/tectum-ai/tectum` with
   **"sync when commits are pushed"**. Forgejo then forwards each release.

| | Direct push (default) | Forgejo public repo + push mirror |
|---|---|---|
| GitHub credential | a deploy key on the publishing machine | a key or token stored in Forgejo |
| Who can publish | whoever holds the deploy key | anyone with write access to `<repo>-public` on Forgejo |
| Failure mode | the push fails, visibly, in the script | mirror errors show only in Forgejo's mirror settings |
| History on GitHub | exactly the release commits | the same, as long as nothing else is pushed to `<repo>-public` |
| Risk to watch | none beyond the key | a mirror accidentally set on the private repo publishes everything |

The direct push is the default because its single failure mode is loud, and it keeps the
GitHub credential off the Git server.

## Checklist before every release

- `make test` passes on the private `main`, including the no-site-data and export tests.
- `.site-terms` is present and current. Add any new hostname, account or address the
  site has picked up.
- The dry run passes, and its file count and hash have been read.
- After pushing, check the repository on GitHub: one new commit, author `tectum-ai`, and
  no `.reports/`.
