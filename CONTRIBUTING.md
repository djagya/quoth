# Contributing to quoth

Thanks for helping. quoth holds people's private memory, so the bar is correctness and
privacy first, features second.

## Set up

```bash
uv sync
uv run pytest -q
```

Python 3.13+ and [`uv`](https://docs.astral.sh/uv/) are required. Tests use the synthetic
`hash-ngram` embedder, so no model files are needed. Tests that need the real models
skip without them; run the full suite with real models in Docker (README: "Real models in
Docker"). [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
explains how the pieces fit together.

## Before you open a pull request

- Run the full test suite locally and note the result in the PR description.
- Add or update tests for the behaviour you change.
- Keep one change per pull request, and describe what it changes and why.
- Bump `version` in `pyproject.toml` when the change ships in the wheel, and add a line to
  [`CHANGELOG.md`](CHANGELOG.md).

## Commit messages

quoth uses [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/). `main` is
squash-merge only and the squash commit takes the **pull request title**, so the title is
what must follow the format; CI checks it (`conventional-title`) and merging needs it green.
Write your branch commits the same way.

```
<type>[(scope)][!]: <description>
```

| Type | Use for |
|---|---|
| `feat` | a new capability users can see (CLI, MCP, sidecar, plugin, memory page) |
| `fix` | a bug fix |
| `perf` | faster or leaner, same behaviour |
| `refactor` | code change with no behaviour change |
| `docs` | documentation only |
| `test` | tests only |
| `build` | packaging, dependencies, the Docker image |
| `ci` | GitHub workflows and Dependabot |
| `chore`, `style`, `revert` | maintenance, formatting, reverting a commit |

- Scope is optional and names the area: `sidecar`, `ledger`, `mcp`, `cli`, `evals`, `plugin`,
  `page`, `snapshot`, `deps`.
- Description: imperative, lower-case start, no trailing period, at most 100 characters in all.
- A breaking change gets `!` after the type or scope (`feat(cli)!: …`) and a
  `BREAKING CHANGE:` paragraph in the body (the PR description becomes the commit body).

Examples: `feat(models): verify every download against its pinned sha256`,
`fix(sidecar): reject a negative Content-Length`, `build(deps): bump numpy from 2.3 to 2.4`.

## Rules that keep snapshots valid

- **The index contract.** `tests/test_index_contract.py` pins what a build stores for a fixed
  vault, the vector of each passage, and the code of every file that builds the index. A content
  pin that moves means your change makes every existing index different from what the code builds:
  raise `INDEX_CONTRACT` or `EMBEDDING_CONTRACT` in `src/quoth/refresh.py` as the message says,
  never the pinned digest alone (unless only the scope rules in `scopes.toml` changed: the next refresh
  labels every note again), and call it out in the PR and the changelog ("Index rebuild
  needed: yes"). A code pin that moves alone asks for a comparison with the release before your
  change; its message says how. A new feature of the index files needs a note in the sample vault
  that shows it. See [`docs/FRESHNESS.md`](docs/FRESHNESS.md#snapshots-and-the-index-contract).
- **Migrations.** The ledger and the episode lanes hold data that is never rebuilt, so their
  migrations (`src/quoth/ledger/migrations/`, the episodes schema) are additive: add a new
  numbered file, never edit or delete one. The evidence database is rebuilt from the vault, so
  before 1.0 its schema stays one clean file (`src/quoth/migrations/0001_evidence.sql`) edited in
  place; such a change raises `INDEX_CONTRACT` and needs a full `quoth snapshot`.
- **Never delete memory.** Forgetting a claim is `valid_to` / `superseded_by`, not `DELETE`.
  The one exception is vault exclusion: a note excluded from indexing is purged from the next
  snapshot, history included.
- **Read-only serving stays read-only.** `quoth mcp` exposes only read-only tools:
  `evidence_bundle`, and with `--socket` the memory tools `memory_core` and `memory_search`.
  None of them may propose, review, edit or forget a memory, and a tool's error names a code,
  never a path.
- **Public surfaces.** The CLI, the MCP tools, the sidecar's `/v1` API and `quoth.evals` are
  the public API. Document changes to them in `docs/`.

## Privacy

Never commit a personal corpus, snapshot database, private eval data, chat history or model
cache. Everything in `eval/` must be synthetic. CI runs a secret scan (`.gitleaks.toml`).

## Reporting security issues

See [`SECURITY.md`](SECURITY.md). Don't open a public issue for a vulnerability.
