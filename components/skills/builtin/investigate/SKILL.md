---
name: investigate
description: Split a problem into testable hypotheses, collect evidence and reproduce the decisive result.
metadata:
  zero: orchestration
---

Lead an investigation in the current conversation. Describe the observation to explain and what a reliable reproduction looks like.

1. Split the question into independent, falsifiable hypotheses. Open a shared board and assign a read-only subagent to each useful lead with `boards=[board_id]`. Ask each to post the smallest reproducible observation with its source and confidence.
2. Look for contradictions in the board and receipts. Use `wait` for group completion and `message` for focused follow-ups. Track any inaccessible evidence or failed attempts separately from negative results.
3. Reproduce the strongest claim directly. Distinguish observation, inference and open questions. Stop when the evidence answers the question or the remaining uncertainty requires human input.
4. Return the explanation, concrete evidence, a way to check it and the smallest useful next experiment.
