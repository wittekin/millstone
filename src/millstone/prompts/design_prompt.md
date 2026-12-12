Write an implementation design. Read relevant project instructions, code, and tests. Verify the source evidence against the checkout and record material discrepancies.

## Objective and source evidence

{{OBJECTIVE_CONTEXT}}

## Decide what to design

- Keep acceptance cases for one contract together, including compatibility edge cases.
- Look for milestones with independent value and verification. Separate rollout decisions or dependencies can signal distinct milestones.
- For distinct milestones, design the first useful one. List later milestones in order in one or two sentences each. Include future constraints only when they affect a current decision. Flag any unresolved decision that determines where to start.
- Explain the scope decision. The planner should derive tasks only from current criteria, verification, and file changes.

{{DESIGN_WRITE_INSTRUCTIONS}}

Use one stable kebab-case slug for `design_id` and the filename. Keep existing IDs. Copy `opportunity_ref` exactly. Leave it blank for a direct objective.

```markdown
# <Title>

- **design_id**: <kebab-case slug>
- **title**: <Title>
- **status**: draft
- **opportunity_ref**: {{OPPORTUNITY_ID}}
- **created**: <YYYY-MM-DD>

---

## Problem Statement
<Observed behavior and supporting source, file, or test references.>

## Scope
<Scope decision, preserved behavior, and deferred work.>

## Success Criteria
- [ ] <Observable outcome with examples where useful.>

## Approach
<Solution and affected files or artifacts.>

## Verification Plan
<Repo-native check and expected result for each criterion. Distinguish proposed checks from completed ones.>
```

Include alternatives, risks, mitigations, or rollout details where they affect this scope. Write only the design artifact.
