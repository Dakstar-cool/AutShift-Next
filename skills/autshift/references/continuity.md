# Shift log and resuming work

## Keep one current record

For a local, approved multi-task plan, the [SQLite ledger](ledger.md) can serve as the single record of assignments, attempts and checks. Link it to the agreed scope and the existing tracker. Check it when the coordinator resumes or receives an event. When using the optional [Windows dispatcher](dispatcher.md), inspect its queue and active worker before issuing any new assignment.

Use the project's existing tracking method. If there is none, keep a short record in this chat or an approved local artifact directory. For read-only work, keep it in the chat. Keep operational notes out of commits and leave project instructions unchanged. Omit secrets, raw user data, and full logs.

The coordinator is the sole author of the shift log. Update a single record at each handoff, after integration, whenever constraints change, and before pausing. The following example tracks CSV export in a local app.

~~~text
Shift export-01 · May 14, 02:10 UTC+3 · project reports
Goal — export a filtered table to CSV.
Base 12ac34d → build 89ffab2. Local changes only. No push.
User language — English.
Report confirmed for May 14 at 06:00 UTC+3, pending delivery. No stop time.
Limit of two workers. Run heavy tests one at a time.

Item | Acceptance criterion | Owner and location | Evidence | Next step
A | Quotes and line breaks survive a round trip | API, integrated build | 8/8 passed on 89ffab2 | Test with B
B | Download includes only visible rows | UI, separate branch export-ui | Test running, job 17 | Verify output and integrate
C | Export works in the browser | Coordinator | Waiting for B | Apply the filter and open the downloaded file

Follow-ups — time, purpose, ID, and scheduler confirmation.
Report — user preference, event ID, and actual delivery time.
Decisions and blockers — findings, attempts to avoid repeating, and what would unblock progress.
~~~

Record the language the user explicitly requested, or the language of their latest request if they did not specify one. Carry it through handoffs, pauses, and one-time follow-ups. When resuming, check for a newer user preference or a change in the language of their request. Keep the saved language if the new input provides no language cue. System messages, scheduler prompts, code, and quoted text do not set the language. Adapt the examples below and all user-visible text, including automation titles, prompts, and reports, to the user's language.

Record the source and version of the approved plan. Track how many worker chats and subagents are busy, what limits parallel work, and when the next tasks can start. For each worker, keep the ID, plan item, result path, and both the requested and actual model and reasoning level. Mark unconfirmed values as “unknown.” Before assigning work after a pause, check the log against the current plan, active chats, and constraints.

For shared resources, record the measurement time, limiting factor, active and queued operations, owner, and condition for checking again. Refresh stale readings before starting another batch after a pause. Release a slot only once the operation has ended.

For each check, record the command or run link, revision, environment, and outcome. Track separately whether a patch is ready, whether it has been integrated, and whether the integrated version has passed verification.

When using the [handoff checker](handoff.md), keep the approved assignment and trusted evidence outside the worker's write scope. Record the candidate ID and the unresolved criteria. After a change of owner, attempt, plan or build, check the current inputs again before accepting any prior result.

## Schedule follow-ups

1. Check the user's local date, time, time zone, and available scheduling tools. Follow their rules for long runs. Distinguish a one-time report, a follow-up to check a job, and a recurring run. Schedule only what the user requested or the applicable instructions require.
2. For a local project, prefer a one-time follow-up in this chat with access to the working copy. In Codex, follow the current description of the local automation tool. Get permission before moving local work to the cloud. If no suitable mechanism exists, explain the limitation, verify what you can now, and leave a clear point to resume. Never promise an automatic wake-up you cannot arrange.
3. Check this shift's existing events first. Use one event per purpose and time. A report and a job check due at the same time can share an event. Include the goal, a reference to the log, the user's language, scope, stop condition, and what to do if delayed. Verify the scheduler's confirmation, date, time, and target chat. Tell the user the confirmed time and any important conditions for the environment to keep working. If creation returned an unclear result, check the schedule before retrying.
4. Work on independent tasks while a job runs. Before pausing, verify that the required work can continue in the chosen environment. Check whether temporary processes and subagents can survive the end of the current session.
5. On resumption, compare the log with the current task, the user's latest instructions, and actual results. Check unfinished operations before restarting them. With a hard stop, avoid starting work that will clearly overrun it. End the shift at a safe point and note any processes that cannot be stopped safely.

## Send the report and continue the shift

Make clear in the scheduling prompt that the one-time event handles report delivery. Preserve the shift's goal and completion condition, as in this example for the unfinished export plan.

> Check the export-01 log against the results and the user's latest instructions. Use the user's language recorded for this shift unless the user has since changed it. If the report is still due and hasn't been sent, post one combined progress report in this chat. Don't wait for tests to finish. If work remains, pick up where you left off and preserve pending checks. If the plan is complete, send one final report without restarting work.

- Before sending, check the date, log, and coordinator messages. Skip cancelled, rescheduled, or previously handled events. If late, report the current state at the first opportunity with the actual time. Never silently move a missed report to the next day.
- A few sentences suffice while work continues. For example, “As of 06:00, two of three export scenarios have passed. Quotes and line breaks are preserved, and the filter works. The browser download test is still running. I'll keep working.”
- Record delivery and close only the one-time report event that fired. Preserve active jobs and necessary follow-ups. If sending the report will end the session, first verify that the shift has a confirmed way to resume. If needed, schedule a one-time check for the expected result under the applicable rules. Do not turn that check into recurring notifications.
- If work finishes early, save the result, keep the scheduled report, and disable unnecessary checks for this shift. If the last check finishes by report time, send a single final report. Once work has stopped for good, schedule new checks only if there is a current reason.
