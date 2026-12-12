# Accounts and browser sessions

The incident API stores accounts in the product database selected by
`DATABASE_URL`. Phase 1 provides Argon2id password storage, internal account
operations, role history, a schema for server-side sessions, and an operator
command to provision the first administrator. Phase 2 adds product login,
logout, and session lookup. The product dashboard and incident data require an authenticated account. Course requests run in isolated synthetic stores.

## Data model

| Table | Purpose |
| --- | --- |
| `auth_users` | Immutable user UUID, normalized login identifiers, password hash, display name, activation and password-change flags, UTC timestamps. Disable an account to preserve its identity and history. |
| `auth_roles` | Predefined role names and descriptions, seeded idempotently by Alembic. |
| `auth_user_roles` | Grants and revocations with UTC timestamps, actor IDs when available, and reasons. A partial unique index permits one unrevoked assignment per user and role. Regranting adds a row. |
| `auth_user_sessions` | Session UUID, user UUID, unique 64-character token digest, expiry and revocation timestamps. This table is reserved for hashed tokens. |
| `incident_reviews` | Optional `reviewer_user_id` references the user UUID. Historical reviewer strings and response fields are preserved. Review submissions still populate the reviewer string. |

Historical reviews have a null user ID. The migration does not infer identities
from submitted reviewer strings. Account writes run in transactions. PostgreSQL
serializes them using the predefined administrator row. SQLite takes its write
lock before reading account state. This lets concurrent requests check the
last-active-administrator rule against committed state. The service also
revokes sessions atomically when it disables an account or changes its password.
Account lookups exclude disabled users unless the internal caller explicitly
asks to include them.

## Roles and passwords

| Role | Intended access |
| --- | --- |
| `CONTRIBUTOR` | Contribute incident information. |
| `REVIEWER` | Perform human incident review. |
| `ADMINISTRATOR` | Manage accounts and role assignments. |

Each role is granted separately. An administrator needs an explicit
`REVIEWER` grant to acquire reviewer privileges when endpoint enforcement is
added.

Passwords must be valid Unicode and contain 15 to 1,024 characters. Spaces and
Unicode are accepted as entered, without truncation or character composition
rules. Argon2id uses the hashing library's default parameters and generates a
random salt for every hash. Stored hashes include the parameters needed for
verification and for deciding when to upgrade a hash. Usernames accept ASCII
letters, digits, dots, underscores, and hyphens. Email addresses accept
conventional ASCII mailbox addresses, including punycode domain labels. The
service trims surrounding whitespace and stores both login identifiers in
lowercase. Database constraints reject duplicates and noncanonical case.

## Migrate and provision

Install the service dependencies and set `DATABASE_URL` explicitly in a trusted
shell. For a local example in PowerShell:

```powershell
python -m pip install -r requirements-dev.txt
$env:DATABASE_URL = "sqlite:///./auth-verification.db"
python -m migration_tools upgrade
python -m create_admin
```

For an intended PostgreSQL deployment, open a trusted operator terminal with
access to the product database. Inject the product URL from the deployment's
secret store as `DATABASE_URL`, verify the target and schema, then run the
same migration and provisioning commands from the deployed revision. Use a
direct terminal so password entry is hidden. Keep the URL and password out of
source control, command arguments, and shared terminal output.

Product startup also runs Alembic against its selected database and then runs
the existing legacy review and relation backfills. Revision
`0004_account_foundation` upgrades `0003_team102_identity`, preserving incident
and source report history. The migration command can also create a fresh
database or adopt a complete legacy schema that passes the existing checks.
The bootstrap command requires an explicit environment variable and a
database already at the current Alembic head. It prompts for identity details
and password confirmation, grants only `ADMINISTRATOR`, and refuses to run
when an active administrator already exists. Startup creates no account.

## Course isolation and next phase

Course requests still use a disposable SQLite file or a generated PostgreSQL
schema with no fallback to the product schema. Each course store has an empty
local user table to satisfy the shared review foreign key. Course stores do
not contain product accounts, roles, or sessions.

## Browser authentication

The delivery app uses its configured `PUBLIC_BASE_URL` as the trusted origin.
For the standalone incident app, set `AUTH_ORIGIN` before starting the service.
Use the exact browser origin, including any non-default port. The local delivery
factory uses `http://127.0.0.1:8002`. HTTP is accepted only for explicit loopback
origins.

| Endpoint | Request | Success |
| --- | --- | --- |
| `POST /auth/login` | Same-origin JSON with `identifier` (username or email) and `password` | `200`, session cookie, identity, current roles, and `csrf_token` |
| `GET /auth/me` | Session cookie | `200`, identity, current roles, and `csrf_token` |
| `POST /auth/logout` | Session cookie, matching `Origin`, and `X-CSRF-Token` | `204`, server-side revocation and cookie removal |

Authentication responses use `Cache-Control: no-store`. The production cookie
is host-only, `HttpOnly`, `Secure`, `SameSite=Lax`, and named
`__Host-sec450_session`. Loopback HTTP uses `sec450_local_session`. Each login
creates a random 256-bit token and revokes the session presented by the browser.
The product database stores only the SHA-256 digest. Sessions expire after
eight hours. Signing out, disabling an account, and changing its password
invalidate affected sessions immediately. Accounts flagged for password change
require an operator password reset through the account service before signing in.

Login uses an exact `Origin` match and a JSON request to protect against login
CSRF. Logout uses the same origin check and a token tied to the session cookie.
The same-origin client can retrieve the CSRF token again from `/auth/me` after
reloading. Login limits are per service process, with 20 attempts per client
address per minute and at most two concurrent password verifications. Proxy
configuration determines the client addresses visible to the service.

Start a disposable local instance using the provisioned SQLite database.

```powershell
$env:AUTH_ORIGIN = "http://127.0.0.1:8000"
python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/auth/docs` to try login and session lookup. Copy
`csrf_token` from the response into the `X-CSRF-Token` header for logout.
Alternatively, run `python -m pytest -q test_session_auth.py` to exercise the
flow, session revocation, and course isolation using synthetic accounts.

The incident routes still use the historical API contract, and the course and
tester apps retain their existing interfaces. A later phase can apply
`require_authenticated_user` and `require_csrf` to product routes, enforce
individual roles, and attribute review decisions to the signed-in user.
