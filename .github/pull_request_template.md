<!-- Title: a Conventional Commit, e.g. `fix(sidecar): reject a negative Content-Length`.
     It becomes the squash commit on main; see CONTRIBUTING.md "Commit messages". -->

## What and why

<!-- What this changes, and the reason for it. Link the issue if there is one. -->

## Checklist

- [ ] Full test suite run locally (`uv run pytest -q`); result:
- [ ] Tests added or updated for the changed behaviour
- [ ] `version` bumped in `pyproject.toml` and a line added to `CHANGELOG.md` (if the change ships in the wheel)
- [ ] `INDEX_CONTRACT` and `EMBEDDING_CONTRACT` unchanged, or the PR and the changelog say that an index rebuild is needed
- [ ] No private data: fixtures stay synthetic, no corpus, snapshots, chat history or model files
