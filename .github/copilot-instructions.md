# Contributing to MaiBot

- Target `dev` for regular pull requests. `main` receives release PRs from `release/*`. Use Conventional Commits for commits and PR titles. Complete the PR template's AI disclosure and describe the checks you actually ran.
- Use Python 3.12+ and `uv sync --group dev`. Keep `pyproject.toml` and `requirements.txt` synchronized. Run `uv run python .github/scripts/check_dependencies_sync.py`, `uv run ruff check .` and `uv run pytest -q pytests/`. Run `npx --yes pyright@1.1.410` for type checking.
- Keep blocking database, file and CPU work off both asyncio loops. Write synchronous FastAPI handlers as `def`. In an asynchronous path, move blocking calls into `asyncio.to_thread`.
- Resolve existing chat sessions through `chat_manager` using the platform, target and chat type. Reserve `SessionUtils.calculate_session_id` for stream creation and registration.
- Treat `src/A_memorix/core/` as read-only here. Consult the subtree modification policy before editing memory integration. Keep `src/config/legacy_migration.py` frozen. Change configuration templates and their version for configuration updates.
- For Dashboard changes, use Bun in `dashboard/`. Run `bun install --frozen-lockfile`, then the relevant `bun run typecheck`, `bun run lint` and `bun run test:run` checks. Build substantial changes with `bun run build`.
- Maintain Chinese source strings and align English and Japanese prompt templates. Update prompt translations in the same change; route ongoing UI translations (`locales/` and dashboard) through Crowdin and review the returned `l10n_dev` PRs.

See [AGENTS.md](../AGENTS.md), [CONTRIBUTING.md](../CONTRIBUTING.md) and the [i18n guide](../docs/i18n.md).
