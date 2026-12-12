Break this design into ordered, atomic tasks:

{{DESIGN_CONTENT}}

Current tasklist:

{{TASKLIST_CONTENT}}

Plan only the design's current scope. Treat later milestones as context. Classify each current criterion and verification step by who can perform it.
Map implementation, automated safeguards and reproducible checks to builder tasks.
Keep live deployment confirmation, publishing, signoff, tag movement and device checks on the operator checklist.
For each true prerequisite name only the tasks that must wait. Post-release checks do not block implementation.
Never invent tickets, placeholder dependencies or a release protocol for human actions.
Treat existing context, evidence and gate records as read-only, even if they appear duplicated. Use the existing backlog to identify duplicates and prerequisites.

Each task must be:
- small enough to fit within `{{MAX_LOC}}` estimated LoC
- single-concern rather than bundling multiple goals
- low-fanout: touch as few subsystems, files, and interfaces as practical
- fully specified at the task boundary so in-scope work and handoffs are unambiguous
- independently verifiable
- understandable in isolation by a stateless builder
- ordered so dependencies come first

Required metadata for every task:
- `Est. LoC`
- `Tests`
- `Risk`
- `Criteria`
- `Context` or `<!-- context: path -->`

Use the `Tests` field for the main verification step even when the task is non-code.
That field may name automated tests, manual checks, artifact review steps, or another concrete validation method.

Risk guidance:
- `low`: localized and easily reversible
- `medium`: user-visible, multi-file, or moderate coordination
- `high`: security/data-sensitive, cross-cutting, migration-like, or hard to reverse

Keep implementation and regression cases for one contract together when they fit. Record unresolved decisions that block current work as explicit prerequisites. Use the provider's native dependency mechanism when available.
Leave the existing backlog unchanged. Propose only new tasks.

{{TASKLIST_APPEND_INSTRUCTIONS}}

Task fields (use the provider instructions above to write them):

```markdown
### <Design Title> Implementation

- [ ] **Task Title**: Full description...
  - Est. LoC: <must be ≤{{MAX_LOC}}>
  - Tests: <verification step>
  - Risk: <low|medium|high>
  - Criteria: <observable outcome and relevant design criterion>
  - Context: <files, boundaries, and prerequisite IDs the builder needs>
```
