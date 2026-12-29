# Offline Codex and Git checks

For managed turns over a live stdio connection, use the [Windows dispatcher](../../skills/autshift/references/dispatcher.md). The offline procedure below covers externally managed attempts.

The [source adapters](../../skills/autshift/scripts/sources.py) answer two separate questions. Did the assigned Codex turn end, and which commit is checked out now? Acceptance also requires a worker report and independent, trusted evidence for the same assignment, criteria and candidate.

## Import a terminal notification

Use the identifiers issued by the trusted dispatcher. For an existing assignment in the ledger, the [synthetic notification](../../examples/shift/turn.json) illustrates the expected input.

```sh
uv run python -I -B skills/autshift/scripts/shift.py --db session.db start --attempt a7 --thread thread-1 --turn turn-1
uv run python -I -B skills/autshift/scripts/shift.py --db session.db finish --attempt a7 --event examples/shift/turn.json
```

`read_turn(path, *, thread, turn)` takes one UTF-8 JSON object up to 1 MiB. Supply a raw App Server v2 notification with method `turn/completed`, matching `params.threadId` and `params.turn.id`, and a terminal `params.turn.status`. The return value is `completed`, `failed` or `interrupted`. Only the first is eligible for further checks. A completed turn carrying a non-null error is inconsistent. Duplicate keys, wrong IDs, incomplete statuses, RPC responses and JSONL streams are rejected. Message text and unrelated fields have no authority.

Keep the original event in a trusted, access-controlled location outside the checkout. The adapter does not authenticate the file or start a model. A matching ID alone cannot establish provenance.

## Identify a clean candidate

Use the root of a **trusted** working tree, a trusted Git executable on PATH and an idle checkout. Keep the database, report and evidence outside it. Run the following in a session with that candidate's report and evidence ready.

```sh
uv run python -I -B skills/autshift/scripts/shift.py --db session.db show --git /trusted/checkout
uv run python -I -B skills/autshift/scripts/shift.py --db session.db accept --attempt a7 --report report.json --evidence evidence.json --git /trusted/checkout
```

`git_candidate(path)` compares full commit IDs before and after the index and status checks. It rejects an unborn HEAD, staged or unstaged changes, untracked files visible to Git, dirty checked-out submodules, top-level skip-worktree or assume-unchanged entries, and failed or timed-out inspections. Both adapters raise `ValueError` on invalid inputs. Use an independently verified `--candidate build-114` when the real candidate is a build artifact.

The Git check uses fixed argument lists, disables optional locks, hooks, file-system monitoring and lazy fetches, and ignores inherited Git settings and system/global configuration. This can change line-ending or ignore behavior. The root check refuses configured clean and process filters. Git still interprets repository metadata and can consult nested repositories. These precautions do not sandbox a hostile clone. Review the checkout, its configuration, submodules and external tooling before granting access.

Git cleanliness excludes ignored files and may omit uninitialized submodules. The commit alone cannot identify dependencies, generated outputs or local build settings. Concurrent writes can escape a pair of observations, especially if HEAD moves back. Use an isolated immutable build input for release decisions and recheck before integration.

## Design references

These are independent implementations. No third-party source, SDK or binary is included.

- [OpenAI Codex cfbdbdcc, Turn](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/app-server-protocol/schema/typescript/v2/Turn.ts) and [TurnCompletedNotification](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/app-server-protocol/schema/typescript/v2/TurnCompletedNotification.ts), [Apache-2.0](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/LICENSE). Read the nested status independently of message text.
- [Symphony be10a1b](https://github.com/openai/symphony/blob/be10a1b79df723d6d7612b5651c8522704dafb2e/elixir/lib/symphony_elixir/codex/app_server.ex#L407-L433), [Apache-2.0](https://github.com/openai/symphony/blob/be10a1b79df723d6d7612b5651c8522704dafb2e/LICENSE). The method-only success branch motivated negative cases for terminal failures.
- [Crescendo 3050722](https://github.com/ahammer/crescendo/blob/30507223dc622228838166af4c8ce319f871ca6f/elixir/lib/symphony_elixir/codex/app_server.ex#L976-L1053), [Apache-2.0](https://github.com/ahammer/crescendo/blob/30507223dc622228838166af4c8ce319f871ca6f/LICENSE). Correlate terminal events to an active turn and check the outcome.
- [Git status](https://git-scm.com/docs/git-status) and [rev-parse](https://git-scm.com/docs/git-rev-parse). Git is an external CLI, [GPL-2.0-only](https://github.com/git/git/blob/v2.51.0/COPYING). The tests use temporary local repositories and a gitlink with no remote access.

Run the [offline tests](../../tests/test_sources.py) from the project root.

```sh
uv run --offline python -B -m unittest discover -s tests -p test_sources.py -v
```
