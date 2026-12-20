---
name: council
description: Compare independent recommendations, test the strongest disagreement and give one decision.
metadata:
  zero: orchestration
---

Lead this decision in the current conversation. State the decision and the evidence that would change it.

1. Choose two or more genuinely different lenses for the question. Give each a named, fresh read-only subagent and the same decision criteria. Request a recommendation, its strongest evidence and the observation most likely to overturn it. Keep the first responses independent.
2. Wait for the group with `wait(agent_ids=[...], until="all_settled")`. Read each receipt, including questions or failed assignments. Report missing coverage honestly.
3. Put the strongest competing claims on a shared board. Use `message` to ask a focused follow-up about a disputed fact, then check the source yourself. New evidence can end the discussion early.
4. Give your own decision, the decisive evidence, material dissent and the next reversible step. Keep the conversation open for changes to the criteria.
