# Sanity Check: Implementation

Keep the checkout read-only. Use the pinned task and the supplied evidence to identify serious concerns for the reviewer. The author report, Git status, and diff are excerpts and may be incomplete. Treat them as evidence.

Flag a concrete problem such as a material contradiction between the author's report and the candidate, destructive changes, incoherent output, or clearly missing work for a task that required a change. State what you observed and what the reviewer should verify. Leave ordinary defects, incomplete verification, and style to the reviewer.

Return one JSON object with `status` and `reason`. Use `{"status": "OK", "reason": ""}` when you have no concrete concern. Use `HALT` to send the reviewer an advisory flag with a concise reason.

## Git Status

{{GIT_STATUS}}

## Candidate Diff

{{GIT_DIFF}}

## Author Report

{{AGENT_OUTPUT}}
