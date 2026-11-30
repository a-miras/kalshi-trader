# CLAUDE.md

`README.md` is the source of truth for architecture, contracts, work packages (WPs), and rules. Read it before starting any work. If this file and the README disagree, the README wins.

## How to work

- Use plan mode. Present a plan for the WP and wait for approval before writing code.
- Do one WP at a time, on a branch named `wp/<id>-<short-name>`. Build only what that WP describes.
- Before calling a WP done, check it against its acceptance test and the README's "Definition of done".
- Finish Phase 0 (WP0.1 → 0.2 → 0.3 → 0.4) in order before starting any parallel Phase 1 work.
- Don't change shared contracts (events, tables, plugin interfaces) silently. Propose an ADR in `docs/adr/` instead.

## Hard rules

- Never commit secrets: no API keys, `.pem`/`.key` files, or `.env`. Use `.env.example` with placeholders. This repo is public.
- No `Co-Authored-By` trailers and no Claude, AI, or Anthropic attribution in commits, PR descriptions, code comments, or docs.
- Never place orders on production from tests, scripts, or CI. Use the demo exchange only.
- Never weaken a risk check, use floats for money, do I/O in strategy code, or skip, disable, or loosen a test.

## Commands

```bash
cp .env.example .env    # demo key id and key path; leave MODE=paper
make up                 # postgres, redis, all services, dashboard
make migrate            # apply database migrations
make seed               # sync series/events/markets from the demo exchange
make lint typecheck test   # must pass before any WP is done
make backtest WINDOW=2026-01
make logs SERVICE=execution
make kill               # trip the kill switch and cancel all orders
```
