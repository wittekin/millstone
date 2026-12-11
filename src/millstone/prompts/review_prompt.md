Review the candidate diff for the pinned task. Work in `{{WORKING_DIRECTORY}}` and leave files unchanged.

{{TASKLIST_READ_INSTRUCTIONS}}

{{REVIEW_SNAPSHOT}}

## Review Instructions

Use the pinned task and its criteria as the scope. Review the supplied candidate against the stated base when one is provided. Use the builder's report and sanity flags to decide what to investigate. Independently verify each material requirement using the diff, relevant repository evidence, or a focused check. Check that the tests would catch relevant regressions and that the full diff stays within scope.

Request changes for a material defect, a material requirement you cannot verify with the available evidence, or work outside the pinned scope. Explain which work should be reverted, deferred, or narrowed. For each blocker, give the triggering case, expected and observed behavior, and a concrete next check where possible. An empty diff warrants `REQUEST_CHANGES` when the task requires a change.

Use `TASK_IMPOSSIBLE` for a specific impossible or contradictory task requirement. Describe the conflict and recommend the smallest task repair that would resolve it. Use `APPROVED` when the available evidence supports the material requirements and no blockers remain.

Return one JSON object matching the provided schema. Include `status` (`APPROVED`, `REQUEST_CHANGES`, or `TASK_IMPOSSIBLE`), `review`, `summary`, `findings`, `findings_by_severity`, `impossible_condition`, and `tasklist_fix_recommendation`. In `review`, record the evidence behind your verdict and any material check you could not perform.

## Candidate Diff

{{GIT_DIFF}}

{{SANITY_FLAGS}}

## Builder Report

{{AUTHOR_OUTPUT}}
