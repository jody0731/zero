---
name: build-review
description: Give one builder an isolated checkout and an independent reviewer the exact same files.
metadata:
  zero: orchestration
---

Lead a build in the current conversation. Establish the acceptance checks with the user’s constraints and identify any work already in the checkout.

1. Give a single builder `place="worktree"` in a Git project. Include the checks, file boundaries and a request for changed paths and test evidence. Use the original folder for a non-Git assignment with one writer.
2. Read the builder’s settled receipt with `subagents(action="read", id=...)`. Inspect its `worktree.path`, `git_state` and actual changes. Start a fresh read-only reviewer with that absolute checkout path as `place`. Ask for one independent pass with concrete reproducers, file and line references, and a severity for each finding.
3. Resolve the evidence yourself. Send any repairs to the same builder. Verify the acceptance checks in that checkout. Report any untested boundary and make the final engineering decision.
4. Deliver the result in the requested location. State the branch, checkout, changes and exact checks, keeping unintegrated work available. Clean up an accepted checkout only after confirming the user’s changes are safe.
