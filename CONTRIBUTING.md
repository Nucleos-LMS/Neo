# Contributing to Neo

Thanks for helping. Neo is a self-hosted AI agent platform; this file says how
to get a change merged.

## Ground rules
- Be kind. See CODE_OF_CONDUCT.md.
- Never commit secrets, env files, databases, recordings or real customer data.
  Test fixtures use fictional names and addresses only.
- Report security problems privately (SECURITY.md), not as public issues.

## Getting set up
- Read README.md (the map) and ARCHITECTURE.md (how a turn flows).
- Code goes in `neo/`. Runtime state lives under `$NEO_DATA`, never in the tree; take paths from `neo.core.paths`.
- Python tests: run the suite for the area you touched, plus the voice gate:
  `cd neo/channels/voice && python -m pytest tests/ -q` (with the phone agent's venv)
- Web app: `cd web && npm ci && npx vitest run`

## Making a change
1. Open an issue first for anything bigger than a small fix.
2. Branch from the default branch. One change per pull request.
3. Add tests. If you add a safety check or guard, add a test that fails when the guard is removed.
4. Tests must import the tree they live in (paths relative to `__file__`, never absolute).
5. Plain-English commit messages that say what changed and why.
6. Sign off each commit (`git commit -s`), certifying the Developer Certificate of Origin (https://developercertificate.org). No CLA: contributions come in under Apache-2.0, the same license Neo ships under.
7. Lint: `web/eslint-suppressions.json` records the old ESLint errors as a backlog; new violations still fail `npm run lint` in `web/`. After fixing old ones, run `npx eslint . --prune-suppressions` and commit the smaller file (never `--suppress-all` to hide new errors).

## What we will not merge
- Features for one organisation's own apps. Per-app behaviour belongs on an app record, not in core.
- Anything that sends messages, spends money or publishes on a user's behalf without a human approval step.
- New dependencies without a license check (NOTICE lists what we already use).

## Review
A maintainer reviews every pull request. Expect questions; we may ask for smaller changes.
