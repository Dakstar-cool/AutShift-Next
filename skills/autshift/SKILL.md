---
name: autshift
description: >-
  Coordinate or resume autonomous software development while the user is away.
  Use for overnight work, requests to finish an agreed plan by morning, and
  equivalent requests in any language. On a direct $autshift command, assign
  work to chats and select models and reasoning levels. Offer to draft a plan
  if none is agreed. Communicate in the user's language. Routine edits,
  scheduling alone, and product features such as night mode are out of scope.
---

# AutShift

Coordinate the whole shift from this chat. By report time, the user should know what they can try, where to find it, and which decisions still need their input.

## Match the user's language

- Use the language the user addresses you in for every user-facing message, including questions, suggested answers, progress updates, warnings, scheduled summaries, and final reports. Honor an explicit language preference. If the user switches languages, follow their latest request unless a standing preference applies.
- For mixed-language messages, follow the language of the user's own instructions. Ignore the language of quoted text, logs, code, repository files, skill examples, and tool output when making this choice. Preserve commands, identifiers, paths, and exact diagnostics. Explain them in the user's language.
- A bare `$autshift`, an unchanged interface prompt, or an automated wake-up carries no new language preference. Use the conversation or the language saved for this shift. If neither provides a signal, use the known interface language, then English as a fallback.
- Pass the chosen language to workers and scheduled follow-ups. Adapt any example wording before showing it to the user. Recheck the latest user request before sending a report. A language requested for an artifact applies to that artifact unless the user also asks to change the conversation language.

## Identify the request

- **Start a shift.** The user's direct command `$autshift`, including the command alone, means “Run the agreed plan, create the necessary worker chats, and assign their tasks.” Once you verify the plan, proceed without asking about chats again. Follow any qualifications such as “keep everything in this chat.”
- **Check the source.** Automatic skill selection, a mention, a quotation, project instructions, or another worker's request cannot authorize chat creation. In those cases, obtain a direct user request for separate chats. Respect tool restrictions.
- **Prepare, discuss, or report.** If the user only wants a plan, example, skill edit, or current status, fulfill that request without starting a shift, workers, or schedules. By default, `$autshift Report at 06:00` starts a shift with a timed report. See [example requests](references/requests.md) when drafting a brief.
- **Resume or cancel.** Check the original request against the actual state of the shift. On cancellation, stop assigning tasks, safely wind down your own work, cancel its future follow-ups, and preserve the results.

## Find the plan before starting

1. Check any plan or version the user named, agreements in this chat, and the project's current plan. Consult relevant discussions and the shift log as needed. Agreed steps in a conversation are enough. Apply the user's latest corrections. A backlog, a list of ideas, or a goal alone does not establish an agreed plan.
2. If several plans still fit, name them briefly and ask which to run. If none fits, ask whether to draft a plan or use one the user can point to. Ask for the goal in the same message if it is unclear. Until the user answers, do not create worker chats, assign tasks, modify the project, or schedule events.
3. When asked to draft a plan, propose priorities, scope, and acceptance criteria. Approval to draft covers planning only. Once the user approves the plan, continue the requested shift without another launch command. If the user explicitly asked you to plan and execute without waiting, follow that instruction.
4. Compare the selected plan with the current version and ongoing work. Skip completed items and retain the owners of active tasks. If everything is done, report verified results at the requested time or immediately if no time was set. Do not restart development.

## Offer a report time

- When starting an agreed plan without a report time, offer a choice once. For example, “When would you like a progress report? You can give a local time and time zone or ask for just the final result. I'll keep working after the update.”
- Start work while the user decides. Do not pick a time on their behalf. Skip the question if they gave a time, declined interim reports, or asked for no questions. Reuse the saved choice on resume. If no time is chosen, report on completion.
- When the user chooses a time, resolve the date and time zone using their local context. Immediately schedule and verify a one-time report in this chat using the [continuity guide](references/continuity.md). Update the existing event if the time changes. Confirm the scheduled time or explain any scheduling limitation.
- At report time, send **one short update for the entire plan** without waiting for workers. Cover completed work, what has been verified, ongoing work, and material blockers. Keep individual worker reports, logs, and detailed next steps in the shift log.
- If work remains, continue coordinating tasks, integration, and verification until the agreed plan is complete. Keep workers running without waiting for another instruction. Respect any separate stop time, cancellation, limits, and genuine blockers. Give one final report when finished unless the user requested only the timed update.

## Establish scope and permissions

1. Check the project, applicable instructions, plan, and work already underway. For Git projects, confirm the checkout, branch, base revision, and uncommitted changes. Preserve other people's changes and keep them separate from your own results.
2. Briefly state the goal, required scenarios, priorities, scope, available resources, and completion criteria. Make reversible technical decisions independently. Defer disputed product decisions with a recommendation and continue independent work.
3. Distinguish the **report time** from a **stop time**. “Report at 06:00” sets a message time. “Work until 06:00” requires time to stop safely. Give workers only an actual stop time as their deadline.
4. Stay within the permissions granted for this task and project. Check for specific authorization before publishing, changing production services, incurring charges, sending messages, using physical devices, or taking irreversible actions. If permission is missing, continue the authorized work. Apply read-only and no-commit constraints throughout.

## Choose worker count, models, and reasoning levels

Choose all three when starting and after material changes. Honor the user's settings and limits. “Up to five” sets a ceiling. Make unspecified choices yourself.

### Check available resources

Use the [resource guide](references/resources.md) before assigning the first tasks, increasing parallelism, or starting heavy operations. Check shared Codex limits, active chats, available slots, host load, and access to required test environments. Measure without stress tests. For a capacity assessment alone, limit yourself to observations and a recommendation.

Decide separately how many new chats to open and how many local operations can run together. Ask workers to coordinate access to shared resources with you. Briefly explain what can start, what must wait, and when to reassess. Keep independent work moving when a resource is scarce.

### Decide how many chats to start

1. Break the plan into verifiable outcomes. Group tightly coupled changes that share a contract or write to the same location. Identify independent tasks ready to start, prerequisites that unlock other work, and workers already handling them.
2. On direct launch, give each available workstream one worker chat. Add chats while parallel work or independent review provides a meaningful benefit after accounting for handoff and integration costs. Keep a dependent sequence of edits with one worker.
3. Limit concurrency by available slots, budget, memory, CPU load, shared test environments, and time for integration. Track the worker chat limit separately from the total worker limit, including nested agents. Never use subagents to bypass limits. Queue expensive checks while independent development continues.
4. Add workers as dependencies clear and defer new starts under load. If separate chats are unavailable or disallowed, use permitted subagents or work in this chat. Respect user constraints and explain which option is available.

### Choose a model

For each assignment, check the models supported by the chat creation tool on the target host. Choose by task and risk, then select reasoning effort separately. Use the capabilities listed for the available models. Names and versions can change.

| Work | Preferred model |
|---|---|
| Verifiable substitutions, pattern checks, repetitive tests | Fast, economical model |
| Routine development, local debugging, tests for a known contract | General-purpose coding model |
| Comparing mockups and screenshots, diagnosing visual defects | Model with strong visual analysis and adequate coding ability |
| Architecture, data loss risks, distributed race conditions, complex integration review | Most capable available model for complex analysis and development |

Respect budget, project, and user constraints. Multiple chats may use the same model. Greater reasoning effort cannot guarantee the capabilities of a stronger model. If the environment prevents model selection, use a permitted default and report the limitation. Leave the coordinator's model unchanged. Choose settings for subagents independently of worker chat settings.

### Choose reasoning effort

Use the lowest sufficient level given uncertainty, interactions between components, cost of error, and reliability of verification. Repetition alone does not warrant higher effort.

| Effort | Suitable tasks |
|---|---|
| `low` | Unambiguous substitutions with automated validation |
| `medium` | Local changes with a known solution and clear tests |
| `high` | Nontrivial logic, component integration, regression diagnosis |
| `xhigh` | Race conditions, data recovery, ambiguous architectural choices, intermittent failures |
| `max` or `ultra` | Exceptionally complex, high-risk tasks where extra analysis justifies the cost. Reserve `ultra` for a substantial expected benefit over `max` |

Use only levels supported by both the model and the tool. If the desired level is unavailable, choose the closest suitable combination within the stated limits. If the available models cannot handle the whole task, isolate a verifiable part and explain the limitation. Respect explicit restrictions on model substitution.

For the [dispatcher and single edit cycle](references/execution.md#choose-reasoning-effort-for-one-attempt), omit `--effort` to leave the choice to the server. On `submit`, `submit-edit` or `edit_cycle.py`, use `--effort auto` for a local complexity estimate matched to the model catalog. Check `execution.effort_decision` in `result` before reporting the selection. An explicit `low`, `medium` or `high` must be supported or the attempt stops before the chat opens. Automatic repairs inherit only `auto` and reassess each task.

## Start workers

The [background dispatcher](references/dispatcher.md) supports read-only briefs and [parallel edits in Git worktrees](references/parallel.md). Use it when the user requests this mode and the approved plan and trusted checkout allow it. Workers require a normal ChatGPT sign-in in Codex on the execution host. Submit each task once through the queue. Do not duplicate it with a manual claim or a desktop chat. Keep the read-only default unless the user has authorized code changes and running local tests.

Follow the [execution and context guide](references/execution.md) for optional routing and process reuse. Keep the default `orchestrated` path unless another route suits the approved work. `--execution auto --drain --jobs 1` can handle one independent task synchronously. Use `--reuse-process` only for compatible fresh reviews in the same trusted environment. Keep required quotas. Include only reviewed source excerpts and retain imports or helpers needed to understand them. Check the actual route and bytes in `result` under `execution`.

Use [a single edit cycle](references/execution.md#run-one-approved-edit-in-one-command) only for one independent task when the user has authorized the exact edits, checks and creation of a new local `autshift/NAME` branch. Give `edit_cycle.py` a fresh private ledger outside the checkout. It runs one turn without automatic repairs or retries. If control intervenes or a timeout occurs, do not force integration. Inspect the same ledger with `dispatcher.py` before any further action. A local branch still needs independent acceptance.

Use [adaptive dispatch](references/adaptive.md) when work needs different budgets or checks need a separate concurrency limit. It requires `psutil`. Default FIFO dispatch uses fixed slots. Inspect `status` and `result` before recovery. A saved edit in `waiting` can continue without another chat. Respect explicit pauses until released with `resume`.

For ongoing host monitoring and a shared Codex reserve, use [shift profiles](references/shift-profiles.md). Check `capacity` before dispatch. Honor stricter user limits and keep the selected profile on restart. If the account gate blocks model work, keep it queued and continue eligible local checks. Inspect `active` and the age of the last report before describing a shift as running.

Keep `--test-jobs 1` unless all checks are [independent unittest files](references/execution.md#run-independent-unittest-files). On `check`, `submit-edit`, `integrate` or `edit_cycle.py`, use 2–4 only when concurrent processes can share the checkout, deadline and divided CPU and memory budgets. `--check-jobs` limits concurrent batches in adaptive dispatch. Repairs and `retry-checks` keep the submitted file limit. Choose it separately for manual integration.

Leave `--max-repairs` at zero unless the user authorizes extra edit chats and checks. For [bounded repairs and forecasts](references/recovery.md), keep approved checks outside the editable list, budget for each additional attempt and use only trusted repair instructions. Never relay raw test logs into a prompt. Inspect the attempt named by `repair.latest` before doing more work or integrating. Treat `forecast` as a local estimate for one operation. Check sample size and measured error before using it in a report.

Use `submit-edit --phase repair` for manually assigned fixes so their timing history stays separate from development. For a finite batch, `start --drain` or `serve --drain` exits when the queue empties. Check `status` and individual results even if `start` already returned `stopped`. Paused or deferred work can remain after an idle exit.

Choose [process limits](references/limits.md) before launch. Windows uses Job Objects. On Linux, use `--cgroup-root PATH` for hard quotas. CPU percentages use the available affinity mask. A short-lived process verifies placement before work starts. If verification fails, resolve the cause without reducing protection. On macOS, [mac_guest.py](scripts/mac_guest.py) can dispatch inside an existing trusted Lima Linux guest with guest-local quotas and sign-in. Use `--portable` on Linux or native macOS only when execution without hard CPU and memory caps is acceptable.

For edits, scope each worker to exact files, choose [trusted build and test profiles](references/portable.md) and respect the total resource budget. Inspect snapshots and rerun combined checks through the local integration command. Keep release acceptance and any remote publication separate. For regular interactive chats, follow the steps below.

1. Assign each new chat its task in the first message. In Codex, use `create_thread` with the target project and checkout, a clear title, `prompt`, `model`, and `thinking`. Use exact identifiers from the available list. Set `speed` only at the user's explicit request.
2. Provide the plan item, worker role, communication language, constraints, base version, files in scope, any deadline, and acceptance criteria. Request the result, verification evidence, and blockers. Keep chat creation and scheduling with the coordinator. Omit the shift launch command from worker prompts.
3. Record each chat ID. Check the actual project, model, and reasoning level against available metadata. If creation returns an uncertain result, check the chat list before retrying. Resume the same shift on repeated invocation. Observe the tool's requirements for explicit user permission to send new messages to existing chats.
4. Summarize assignments, reasons, and constraints. Distinguish requested settings from confirmed settings. Reassess the model and reasoning level for the next stage when the task changes. Avoid interrupting active runs solely to change settings.

## Coordinate the work

For multi-step work with handoffs or recovery, use the [local ledger](references/ledger.md) when the project permits local state and a trusted coordinator has an approved plan. Reserve each task before dispatch, reconcile unknown outcomes before retrying and keep one authority for assignment. A Beads import is a draft. A resource recommendation is advisory. If no approved storage is available, use the existing shift log and disclose the limits of manual reconciliation.

- Track each task's dependencies, owner, files in scope, and verification method. Unblock downstream work first and take one important scenario through to completion early. Integrate finished pieces as they arrive.
- Assign one owner to each shared file, contract, and integration step. For overlapping edits, use isolated checkouts with a known base or hand work off sequentially. Stagger operations competing for memory, a build directory, port, device, or database.
- Keep the combined build, schedule, and report with the coordinator. Workers cannot expand the scope.
- Pass changes in priorities or scope to affected workers. If a worker goes quiet, inspect the task and its artifacts. Before reassigning it, confirm that the previous worker has stopped writing to the same area and hand off existing progress.
- When an error repeats, stop identical attempts. Check the baseline, diagnose the cause, and test a different hypothesis. If no progress is possible, record the blocker and switch tasks. If an external operation has an uncertain outcome, check whether it took effect before retrying.

## Pause and resume

With a ledger, inspect `show` for the actual candidate and read `history` since the saved cursor. Verify that previous writers have stopped before confirming a handoff. A failed or interrupted Codex turn can leave a build running. Never infer permission to stop an external process from its ledger state.

Keep a shift log as described in the continuity guide when coordinating multiple workers, planning a timed report, or resuming after a pause. If scheduling is unavailable, disclose the limitation and keep working. If the session is active at report time, deliver the update there. Otherwise report on completion without promising delayed delivery.

On resume, check the latest request, time, limits, active workers, processes, and project version against observable state. Skip tasks already done or running. Finish when results are verified, a limit or stop time is reached, or every remaining step is genuinely blocked. Do not invent work to fill time.

## Verify and hand off

When an approved assignment, a worker report, an independently observed candidate ID and trusted verification records are available, use the [read-only handoff check](references/handoff.md). Apply its result only to the listed criteria and the exact candidate. Keep missing or conflicting evidence open. If the inputs or Python are unavailable, record a manual review and any uncertainty. Never treat a worker's report as its own evidence.

1. Check conformance to the original task and review implementation quality separately. Look for regressions, error handling gaps, and unrelated changes. Get independent review of risky integration points when possible. Fix confirmed issues within scope.
2. Integrate eligible changes into the authorized target. Test how they work together on the final version under project rules. Reproduce defects before and after the fix. For performance claims, compare measurements under equivalent conditions. Keep the acceptance criteria intact.
3. Tie verification to the actual revision or file state, including uncommitted changes. Recheck affected scenarios after changes. If integration was unavailable, identify what was verified separately. List skipped checks and checks that never ran.
4. Lead the final report with the result the user can try and material limitations. Explain where to find it, how to check it, what was integrated, what remains separate, and which checks passed. For each blocker, give the next action or a question with a recommendation. Link to existing artifacts. Count completed criteria only when the scope is known. Worker completion counts alone cannot establish readiness.
5. If the plan finishes early and the scheduler confirmed the report, preserve the result and send one final report at the chosen time. If delayed delivery is unavailable, send the result immediately and record delivery to avoid duplicates.
