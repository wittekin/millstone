Review only the tasks created or updated for this planning run.

Design:
{{DESIGN_CONTENT}}

Task access:
{{TASKLIST_READ_INSTRUCTIONS}}

Task IDs:
{{PROPOSED_TASK_IDS}}

Proposed task records:
{{PROPOSED_PLAN}}

Check for:
- coverage of current engineering criteria and reproducible verification by builder tasks
- live confirmation, signoff, release and device checks confined to the operator checklist
- true prerequisites attached to affected tasks without blocking unrelated work
- automated safeguards retained as engineering work
- scope limited to the current milestone, with deferred work excluded
- correct ordering and dependency flow
- tasks that stay single-concern instead of bundling multiple goals
- low-fanout task boundaries with minimal cross-cutting touch points
- fully specified boundaries so a stateless builder knows what is in and out of scope
- enough context for a stateless builder
- realistic independent verification in the `Tests`/criteria fields
- appropriate handling of uncertainty or branching decisions

Return JSON only:

```json
{
  "verdict": "APPROVED" | "NEEDS_REVISION",
  "feedback": ["Major: <task ID or uncovered criterion and the required edit>"],
  "out_of_scope_task_ids": [],
  "score": 0
}
```

Use `NEEDS_REVISION` for missing coverage, deferred tasks, or material execution gaps. List the exact IDs of proposed tasks that must be removed because they are out of scope.
Report manual-only tickets in out_of_scope_task_ids for removal. Missing engineering coverage or a missing material prerequisite blocks approval.
Once those boundaries hold, approve sound engineering work. Do not demand extra operator rehearsals, locking, rollout details or edits to existing evidence. Treat repository files and gate records as read-only.
Report the advisory `score` on a 0–10 scale.
