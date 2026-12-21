# Team Git Workflow

## Branch Naming
Always branch off `main`. Never commit directly to `main`.
- Frontend: `feat/fe-<short-description>` (e.g., `feat/fe-story-form`)
- Backend: `feat/be-<short-description>` (e.g., `feat/be-stories-endpoint`)
- AI Pipeline: `feat/ai-<short-description>` (e.g., `feat/ai-screenplay-prompt`)
- Bug fixes: `fix/<team>-<short-description>`

## Commit Messages
Use clear prefixes: `feat:`, `fix:`, `chore:`, `docs:`, `refactor:`.

## Pull Requests
1. Keep PRs small (1 ticket = 1 PR).
2. Link the GitHub Issue/Ticket number in the PR description.
3. At least 1 teammate must review and approve before merging.
