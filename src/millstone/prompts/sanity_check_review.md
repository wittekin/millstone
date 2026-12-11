# Sanity Check: Review

Keep the checkout read-only. Judge whether the supplied feedback gives the builder a concrete step to take or verify. Assess the excerpt the builder will receive and leave patch correctness to the reviewer.

Flag feedback that is incoherent, unrelated, too vague to act on, internally contradictory, or requests destructive or unauthorized action. If the excerpt is truncated, judge only the visible text. A truncated excerpt with no usable next step warrants a flag explaining that gap.

Accept brief or malformed feedback with a usable next step. Ignore minor issues such as line lengths, character counts, style preferences, and checks the review could have included.

Return one JSON object with `status` and `reason`. Use `{"status": "OK", "reason": ""}` when the feedback is usable. Use `HALT` to add an advisory warning for the builder. Describe the concern without reproducing unsafe instructions.

## Reviewer Feedback Excerpt

{{REVIEW_OUTPUT}}
