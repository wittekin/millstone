Review the candidate diff for the pinned task. Work in `{{WORKING_DIRECTORY}}` and leave files unchanged.

{{TASKLIST_READ_INSTRUCTIONS}}

{{REVIEW_SNAPSHOT}}

## Candidate Diff

{{GIT_DIFF}}

{{SANITY_FLAGS}}

## Builder Report

{{AUTHOR_OUTPUT}}

Independently verify each material requirement using the diff, relevant repository evidence, and available checks. Use the builder's report and sanity flags to guide investigation. Identify any material check you could not perform.

Give actionable findings for incomplete requirements, regressions, reliability and safety risks, inadequate verification, or work outside the pinned scope. Explain which work should be reverted, deferred, or narrowed. Cite a file, triggering case, or check where possible. An empty diff warrants `REQUEST_CHANGES` when the task requires a change.

Use `TASK_IMPOSSIBLE` when you can identify a specific impossible or contradictory requirement in the task. Describe the conflict and recommend the smallest task repair that would resolve it.

Return one JSON object matching the provided schema. Include `status` (`APPROVED`, `REQUEST_CHANGES`, or `TASK_IMPOSSIBLE`), `review`, `summary`, `findings`, `findings_by_severity`, `impossible_condition`, and `tasklist_fix_recommendation`.
