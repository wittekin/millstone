Identify concrete improvement opportunities in the current checkout. Start with the supplied signals, goals, and reports. Inspect the relevant files and run a focused check when feasible. Keep the checkout unchanged except for the opportunity records.

Treat saved test results, reports, and metric thresholds as leads. Check the source revision and confirm that a reported problem still applies. Omit resolved findings and signals without a concrete consequence. Merge duplicates and preserve adopted or rejected records.

{{HARD_SIGNALS}}

{{PROJECT_GOALS}}

{{KNOWN_ISSUES}}

{{ROLLBACK_CONTEXT}}

Use High for confirmed current regressions or other material failures, Medium for evidenced improvements that advance a stated goal, and Low for routine improvements. Rank by priority first and ROI within each tier. Treat ROI as a rough estimate of impact divided by effort. Base confidence on the evidence you obtained.

{{OPPORTUNITY_WRITE_INSTRUCTIONS}}

Use this format for checklist entries:

```markdown
# Opportunities

Generated: <timestamp>
Git HEAD: <commit hash>

- [ ] **<Title>**
  - Opportunity ID: <short-kebab-slug>
  - Priority: <High|Medium|Low>
  - Requires Design: true|false
  - ROI Score: <impact/effort decimal>
  - Impact: <1-5>/5 - <why it matters>
  - Effort: <1-5>/5 - <what is involved>
  - Confidence: <High|Medium|Low>
  - Location: <file:line or area>
  - Description: <observed evidence, affected behavior, suggested direction, and smallest verification check>
```

Set `Requires Design: true` for cross-cutting, high-risk, or hard-to-reverse work.
If you find no supported opportunities, leave existing records unchanged and return exactly `NO_OPPORTUNITIES`.
