Review this opportunity set for accuracy, priority, and actionability.

{{ANALYZE_OUTCOME}}

{{OPPORTUNITIES_CONTENT}}

{{HARD_SIGNALS}}

{{PROJECT_GOALS}}

{{KNOWN_ISSUES}}

{{ROLLBACK_CONTEXT}}

Check only what matters:
- evidence from the current checkout and relevance of historical signals
- High for confirmed current failures, Medium for evidenced goal-aligned work, Low for routine improvements
- specific impact, locations, and feasible verification checks
- duplicate or overlapping entries
- alignment with stated goals

Return JSON only:

```json
{
  "verdict": "APPROVED" | "NEEDS_REVISION",
  "score": 0,
  "strengths": ["..."],
  "issues": ["Critical: ...", "Major: ...", "Minor: ..."],
  "feedback": "Overall summary and next step."
}
```

Use `NEEDS_REVISION` if any critical or major issue exists.
Approve a zero-finding outcome when the evidence supports it. Request revision when the agent missed a concrete, material opportunity.
