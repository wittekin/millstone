Review the design against the original objective and source evidence. Use the current checkout to check material claims when needed.

## Objective and source evidence

{{OBJECTIVE_CONTEXT}}

## Design

{{DESIGN_CONTENT}}

Check only material issues:
- Confirm the scope decision. Acceptance cases for one contract belong together. If the objective has independently valuable and verifiable milestones, the design should detail the first useful one. Later milestones should be brief, with cross-phase constraints described only where they affect a current decision.
- Check that the current scope preserves the relevant requirements and existing behavior, and that the planner can distinguish it from deferred work.
- Check that each criterion has a concrete expected result and verification step, and that the approach fits the repository. Review tradeoffs, rollout, and risks to the extent they affect the current decision.

Request revision only for a defect that would change the current implementation, its verification, or an important constraint. Ask for a targeted edit to the affected section. Leave future milestone questions for the milestone where they matter.

Return JSON only:

```json
{
  "verdict": "APPROVED" | "NEEDS_REVISION",
  "strengths": ["..."],
  "issues": ["Concrete edit instruction..."],
  "questions": ["Clarifying question..."]
}
```

If revision is needed, every issue must describe a concrete change to the current document.
