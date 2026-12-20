# Tools

## worktrees
Manage this session’s additional Git checkouts. Each has a path, branch and base commit. The session workspace stays in place. Diff lists changed files and previews one path against the base. Removal keeps branches with new commits and pre-existing branches.

- `action` (string, required): create, list, diff or remove.
- `branch` (string, optional): Branch name for create. Defaults to a fresh branch from HEAD.
- `path` (string, optional): Absolute checkout path from create or list for diff or remove.
- `file` (string, optional): Checkout-relative file to preview for diff, defaulting to the first change.
- `force` (boolean, optional): Discard uncommitted edits during remove.

```json
{"parameters":{"action":{"enum":["create","list","diff","remove"]}}}
```
