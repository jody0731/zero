# Z.E.R.O. — Developer Guide

Architecture, design principles, and user guides live in [README.md](README.md) and [docs/architecture.md](docs/architecture.md).

## Environment & Tests

- **Runtime:** Free-threaded `CPython 3.14.10t` (`Py_GIL_DISABLED=1`, `GIL=False`) in `.venv/`.
- **Development dependencies** include `pytest` and `pytest-xdist` alongside `requirements.txt`. Browser tests use Chrome or Chromium and Playwright. From the checkout root, `npm install --no-save --package-lock=false playwright@1.65.1` prepares `node_modules/`.
- **Isolated test homes:** Always run tests and ad-hoc probes from a scratch folder outside the repository with `ZERO_HOME=/tmp/zero-test-<id>` and `-p no:cacheprovider` so live user homes and the source tree stay untouched:
  ```sh
  (cd /tmp && ZERO_HOME="$(mktemp -d /tmp/zero-test-XXXXXXXX)" "$OLDPWD/.venv/bin/python" -B -m pytest -q -rs -p no:cacheprovider -n 4 "$OLDPWD/dev/tests")
  ```
- **Two-Manifest Discipline:** Runtime engine files belong in `protocol/engine.txt`; public repository additions (`README.md`, `docs/**`, installers, `.github/workflows/release.yml`) belong in `protocol/repository.txt`; development-only files (`dev/**`, `.github/workflows/zero-native.yml`, `AGENTS.md`) stay in `LEFT_OUT`.
- **Optional lab integrations** use `ZERO_LAB_DIR` or a sibling checkout containing `agents/zero/` (where living product guidance and evidence sit under `agents/zero/plan/{north-star,plan}.md`, `agents/zero/plan/topics/`, and `agents/zero/evals/results/<run>/`). Set the variable to the lab checkout or its `agents/zero/` folder; keep any non-shipping working notes inside this repository under `dev/` (`LEFT_OUT`) so `protocol/repository.txt` manifest checks stay clean. Without a lab, pytest reports which integrations need external inputs with `-rs`. The native runner is `dev/test-native`.

## Code Style & Git Hygiene

- Place comments on their own line above the code, never trailing at the end of a line.
- Use clear, plain, self-describing names read where they sit.
- Keep the source strictly single-schema (`store.FILE_FORMAT` migrations live exclusively in `home_update.py`).
- Inspect `git status` before committing, stage files explicitly by name, and never include AI contributor attribution (`Co-Authored-By:` or `Generated with` lines).
