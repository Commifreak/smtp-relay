# smtp-relay – project conventions

## Architecture

One Python process (`app/main.py`) runs everything in a single asyncio loop, with SQLite in
`/data/smtp-relay.db`:

- `app/smtp_server.py` – SMTP listener (aiosmtpd). Policy: allowed client networks, the sender must match a
  pattern of an enabled relay, optional recipient list. Every protocol line in both directions is stored as a
  transcript (`sessions`, `transcript` tables); credentials are masked.
- `app/delivery.py` – store-and-forward queue: each message is stored, delivered immediately, permanent
  rejections (5xx) go back to the client, temporary failures are retried until the queue lifetime ends.
- `app/relays.py` – relay servers; routed on every attempt by the most specific sender pattern
  (exact address > `@domain` > `*`). Each relay has its own credentials and sender rewriting.
- `app/rewrite.py` – header rewriting on the raw bytes; `app/relay.py` – smtplib transport with transcript.
- `app/alerts.py`, `app/telegram.py` – alert mails (queued messages with `is_notification = 1`, which never
  trigger alerts themselves) and Telegram messages, throttled through the `alert_state` table.
- `app/auth.py` – local admin account (scrypt), server-side sessions, reverse proxy header SSO (only from
  trusted networks). The initial password is printed to stdout until the setup wizard is completed.
- `app/config.py` – `DEFAULTS` are settings editable in the UI, `INTERNAL` is state managed by the app.
- `app/web.py`, `app/templates/` – web UI and setup wizard (FastAPI, Jinja2, plain CSS/JS, no framework).
- `app/migrations.py` – numbered database migrations (see below).

## Decisions made with the maintainer

Ask before changing any of these:

- Configuration happens only in the setup wizard and the web UI; there is no `.env`. The only environment
  variables are `TZ`, `LOG_LEVEL`, `RESET_ADMIN_PASSWORD`, `TLS_CERT_FILE`/`TLS_KEY_FILE`,
  `SMTP_LISTEN_PORT`, `WEB_PORT` and `DATA_DIR`. The wizard shows no preset relay values.
- Delivery always goes through the queue; there is no pass-through mode.
- The sender patterns of the relays are the allowlist: no default relay, no failover between relays.
- Sender rewriting is configured per relay and is not applied to alerts.
- Image tags: every push to `main` publishes `latest`; a tag `v1.2.3` publishes `1.2.3`, `1.2` and `1`.
  No `sha-…` tags and no `edge` tag.
- CI builds the Docker image and runs the tests inside it, so the Dockerfile is the single source of the
  Python version.
- Security scans in CI (test job, also weekly on Monday): `pip-audit` (version in `requirements-audit.txt`,
  own venv inside the image) fails on any finding; Trivy (official image pinned by tag and digest, not
  `trivy-action`) lists everything and fails only on HIGH/CRITICAL with a fix. Accept a finding only in
  `.trivyignore.yaml`, as narrow as possible (purls) and with a reason.
- License MIT, copyright “Commifreak”.

## Language

Everything in the repository is English: code, comments, UI texts, log output, README, commit messages and
pull requests.

## Database migrations

Every change that existing installations need applied to their database (new or changed columns, tables,
indexes, moved or converted data, renamed settings) is a **numbered migration** in `app/migrations.py`:

- Append a `Migration(<next id>, "<short description> (<next release version>)", <function>)` to `MIGRATIONS`. Never
  change, reorder or remove released migrations.
- The function must be **idempotent** (a database may already contain the change, e.g. from an older
  ad-hoc upgrade) and return a short result text such as `"added 2 column(s)"` or `"already up to date"`.
- It runs inside a transaction; raise an exception to roll it back. The container then refuses to start.
- Do not alter tables in `Database.__init__` or anywhere else at startup. `SCHEMA` in `app/db.py` only
  holds the base tables; new tables may be added there with `CREATE TABLE IF NOT EXISTS`, but changes to
  existing tables belong in a migration.
- On container start, pending migrations are announced and reported in a block on stdout (with a backup in
  `/data/backups/` beforehand). Keep it that way for every migration; new databases are migrated quietly.
- Add a test in `tests/test_db.py` that runs the migration against a database in the old state.

## Releases

- The version comes from the release tag only; there is no version number to maintain in the code. CI
  passes the tag (`v1.2.3` -> `1.2.3`) as the `APP_VERSION` build arg into the image, where
  `app/__init__.py` reads it from `SMTP_RELAY_VERSION`; images from `main` show `main-<commit>`, local runs
  `dev`. Versions follow semver; breaking changes to configuration or behaviour need a new major version.
  Name the tag to set in the pull request's "After merging" section.
- Release images are built by tagging the merge commit on `main` with `v<version>`; tags cannot be pushed
  from Claude Code sessions, the maintainer sets them.
- `docker-compose.yml` pins the major version tag (`:1`), so existing deployments never jump to a new major
  version.

## Tests and screenshots

- Run `pytest -q` before every commit.
- When the UI changes visibly, update the screenshots in `docs/screenshots/` (demo data with `example.com`
  addresses only, light mode, 1280 px wide; `mobile.png` shows phone width).
- Demo data for screenshots: create a database in a temporary `DATA_DIR` with the app's own modules
  (`open_database`, `Settings`, `set_credentials`, `set_internal(setup_completed=True)`, `Relays.save`),
  run aiosmtpd `Controller`s as fake upstream relays, send demo mails with smtplib, then capture pages with
  Playwright (preinstalled in cloud sessions). Relay hosts can be switched to realistic names after the demo
  mails were sent.

## Workflow

- One branch per change, created from the current `main`, and a pull request to `main`. Never commit to
  `main` directly. Merge with a merge commit, not squash or rebase: stacked pull requests rely on it.
- Commit as `Claude <noreply@anthropic.com>`; a stop hook flags other committer addresses.
- Pull request descriptions follow the existing ones: Summary, Testing, After merging (the tag to set).
- Dependabot opens one grouped pull request per ecosystem (pip, GitHub Actions, Docker) and week; security
  updates still come as single pull requests. They are tested in the image by CI. If a grouped pull request
  fails because of one dependency, fix it on a branch or add an `ignore` entry rather than merging the rest
  by hand. When two of them conflict, merge one and comment `@dependabot rebase` on the other.

## Claude Code cloud sessions

- Sessions cannot push tags, delete remote branches or use some GitHub API write paths (the proxy answers
  403); the maintainer does these. `gh pr create` fails (no GraphQL): create pull requests with
  `gh api repos/Commifreak/smtp-relay/pulls`; merging with `gh api -X PUT …/pulls/<n>/merge` works.
- Docker: start `dockerd` first. Builds need the agent proxy's CA: copy `/root/.ccr/ca-bundle.crt` into a
  temporary build context, set `PIP_CERT`, `REQUESTS_CA_BUNDLE` and `SSL_CERT_FILE` to it, pass
  `HTTPS_PROXY`/`HTTP_PROXY` as build args and build with `--network host`. If Docker Hub answers 429,
  `DOCKER_BUILDKIT=0` reuses a cached base image. Never commit these workarounds.
- Not reachable from sessions: `api.telegram.org` (Telegram is tested with fakes only), `vuln.go.dev`.

## Open items (as of 2026-12-30)

- `main` has dependency updates since `v1.6.0`; they ship with the next release tag (e.g. `v1.6.1`).
- The Trivy image in `.github/workflows/ci.yml` is not updated by Dependabot: bump tag and digest by hand.
- Maintainer settings: private vulnerability reporting is off although `SECURITY.md` refers to it;
  “Automatically delete head branches” is off and about 20 merged branches remain.
