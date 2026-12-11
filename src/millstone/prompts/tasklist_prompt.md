Implement the pinned task in the working directory `{{WORKING_DIRECTORY}}`.

{{TASKLIST_READ_INSTRUCTIONS}}

Use the backlog for context about the pinned record. Keep all other tasks unchanged, even where their files overlap. If you cannot identify the pinned item or a requirement conflicts with the repository, report the exact blocker. Leave ambiguous task records untouched.

Inspect the existing changes before editing. Make the smallest change that satisfies the pinned criteria and follows the project's conventions. If the task has no recorded criteria, use the requested outcome and the repository to determine how to verify it.

Use the project's checks to verify the changed behavior and the existing behavior it must preserve. Add regression coverage for behavioral changes when appropriate for the project.

When the selected work is ready for review, follow these completion instructions. If the pinned task already has a provisional checkmark, leave it in place.

{{TASKLIST_COMPLETE_INSTRUCTIONS}}

After any completion update, inspect the full candidate diff. Preserve the current backlog order and line endings, and remove any unrelated changes you introduced.

Summarize what changed, the checks you ran and their results, and any material gaps or blockers. Stop after the pinned task. Leave committing and pushing to the workflow.
