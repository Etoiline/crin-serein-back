# Changelog

## 0.5.2 - 2026-12-22

- Add a self-contained API contribution guide, a bug report form and a pull request template, and clarify how to protect Git identities.
- Add an API security policy and a private vulnerability report form with guidance on redacting sensitive data.
- Add an isolated Docker environment for Playwright with the real API, PostgreSQL migrations, Mailpit and Caddy.
- Allow local Vite preview forms on port 4174 by default while preserving explicit origin lists and CSRF checks.
- Fix first-time Linux setup by running initialization as the checkout owner, limiting access to PostgreSQL secrets and checking repeat runs in CI.
- Run strict pip-audit and Docker context checks on pushes, pull requests and weekly builds, configure Dependabot, and provide branch protection rules for import.
- Make the API README self-contained with Swagger screenshots, a Docker quick start, and local API, operations and testing guides.
- Add an interactive first administrator setup and require published terms and configured email before issuing registration links.
- Configure the Railway demo domain and optional HTTPS aliases, validating all origins before generating secrets.
- Scan commit history and merges with Gitleaks on pushes and pull requests, failing CI on potential secrets or incomplete scans without logging sensitive details.
- Exclude keys, database backups and sensitive configuration from Git and Docker builds, and block public snapshots containing tracked files covered by ignore rules.
- Add a tool to prepare a standalone public snapshot with a GitHub noreply identity, excluding private Git history and checking for personal email addresses.
- Fetch monthly reminder previews and undated counts in one SQL query, filtering out one-off reminders outside the selected month.
- Fetch each private horse photo with a single ownership-filtered query and exclude image data from list counts.
- Protect new care events and individual reminders from concurrent horse deletion, and require a horse to remain present until general reminder creation commits.
- Require `X-Revision` and check ownership and revision atomically when deleting horses, care events, and individual or general reminders.
- Update FastAPI, Pydantic, SQLAlchemy, Psycopg, Uvicorn, and backend development tools, and refresh the Poetry lockfile.
- Verify data preservation and constraints across Alembic upgrades and downgrades on a populated database, and wait for PostgreSQL to accept TCP connections before setup.
- Run bounded background cleanup of revoked or expired sessions and expired links, with indexed revocations and PostgreSQL lock skipping.
- Preserve the latest session activity during concurrent requests and return the resulting inactivity deadline.
- Reject stale care, individual reminder, and general reminder updates using atomic revision checks.
- Reject stale horse updates by checking the revision atomically when saving fields and photos.
- Correct and shorten backend comments on account deletion, photo exports, sessions, and quotas.
- Bound account exports by size, row count, time, and concurrency, and stream complete archives from private temporary storage.
- Move expired rate-limit cleanup out of quota checks into bounded periodic maintenance, including demo mode.
- Reduce SQL round trips for private reads while preserving session revocation, activity updates, and current terms checks.
- Separate public authentication workflows, shared email helpers, HTTP middleware, and error handlers while preserving API contracts.
- Expand French documentation for backend modules, migrations, tests, and deployment configuration without changing application logic.

## 0.5.1 - 2026-10-28

- Bound aggregate HTTP body memory and upload time, and prevent account row locks from blocking other users' password verification.
- Isolate rate-limit SQL connections, bound Argon2 processing, and prevent account deletion notification starvation.
- Limit HTTP request bodies to 8 MiB and process photos outside the event loop with bounded concurrency.
- Generate authentication test passwords per process and document public demo credentials for GitGuardian incident triage.

## 0.5.0 - 2026-10-26

- Bound shared demo storage to 15 horses, 200 care events, 100 reminders, and 20 MiB of photos with configurable per-IP write limits and concurrent capacity checks.
- Add password-confirmed JSON/CSV account exports and delayed deletion with access revocation, email reminders, support cancellation, and erasure registry tools.
- Prepare an isolated Railway demo with verified PostgreSQL TLS, restricted accounts, daily data resets, and authenticated web proxying.

## 0.4.0 - 2026-10-26

- Add validated private horse photos saved atomically with profiles and served without loading image bytes in lists.
- Fix PostgreSQL storage for the stallion sex code and cover creation, filtering, and updates with integration tests.
- Paginate owner-scoped horses with SQL search and sex filters and add complete lightweight selector options.
- Add year and month filters to care histories before counting and pagination for expense navigation.
- Paginate effective reminders with date filters and add bounded monthly calendar summaries with complete counts.
- Paginate owner-scoped care histories with filtered totals and add exact monthly expense aggregates.
- Update FastAPI, Pydantic, SQLAlchemy, Alembic, HTTPX2, Ruff, and their locked transitive dependencies.
- Add versioned terms drafts, immutable publications, atomic registration agreements, and private acceptance history.
- Require renewed acceptance after material changes across business APIs, with PostgreSQL concurrency coverage.
- Add protected admin role and account status updates with access revocation and concurrent last-admin safeguards.
- Reject duplicate general reminder creation and require an explicit update by ID to change an existing rule.
- Add admin and user roles, trusted role assignment, and protected user listing with combined role and name or email filters.
- Add owner-scoped manual reminders and automatic schedules calculated from the latest matching care, with calendar intervals and protected migrations.
- Add persistent general reminder rules for all horses, with specific overrides that restore general schedules when deleted.
- Add care text search across notes, products, and professionals, ignoring case and accents while preserving owner checks and combined filters.
- Add owner-scoped account care listing with combined horse and type filters.
- Link the implemented web care workflow from the backend overview.
- Add eight care types and owner-scoped care history CRUD with optional cure end dates and validated inputs.
- Store optional care prices in euros with exact cents, additive migrations, and PostgreSQL coverage.
- Stabilize the untrusted PostgreSQL TLS certificate test with a distinct certificate authority.

## 0.3.0 - 2026-10-11

- Add owner-scoped horse CRUD endpoints, PostgreSQL storage, and birth and profile validation.
- Protect permanent horse deletion with session, origin, and CSRF checks and confirm success only after database commit.
- Normalize changelog list spacing and require consecutive bullets in agent instructions.

## 0.2.0 - 2026-10-08

- Add branded HTML account emails with inline logos, plain-text alternatives, and clearer guidance for existing accounts.
- Add verified email accounts, deferred password setup, Argon2id, revocable sessions, CSRF protection, password recovery, and rate limits.
- Add private password and dual-confirmed email changes, session rotation, Mailpit testing, and PostgreSQL concurrency checks.
- Automate backend checks with GitHub Actions and isolated Docker, Alembic, PostgreSQL permission, and TLS tests.

## 0.1.0 - 2026-10-07

- Initialize the FastAPI backend with Docker Compose, PostgreSQL, Alembic migrations, locked dependencies, and health endpoints.
- Secure database access with verified TLS, separate API and migration roles, isolated secrets, and a private network.
- Add configuration, health, SQL permission, and TLS tests, and require French comments in source and configuration files.
- Add agent instructions for validation commits and explicitly requested releases.
- Initialize the repository and document the planned Crin Serein FastAPI backend.
