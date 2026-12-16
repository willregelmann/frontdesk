# Running on Railway and GitHub

How Front Desk is hosted, and how to set up another service the same way. What each variable means
is in [DESIGN.md](DESIGN.md#running-it).

## What runs

One Railway project, `frontdesk`, with one environment, `production`:

- **`Postgres`**: Railway's managed Postgres, on the volume `postgres-volume`.
- **`frontdesk`**: built from the `Dockerfile` in `willregelmann/frontdesk`, deployed from the
  branch `main` on every push, once the push's checks pass. Its public domain is
  `https://frontdesk-production-05c623d0.up.railway.app`, routed to port 8000. Railway builds with a
  `Dockerfile` at the root of the repo whatever builder the service names. The deploy health check,
  `/health`, and the restart policy, `ON_FAILURE`, are settings on the service and nowhere in the repo.

Its variables:

| Variable | Value |
|---|---|
| `DATABASE_URL` | `${{Postgres.DATABASE_URL}}`, a reference to the database service |
| `BASE_URL`, `PORT` | Set on the service |
| `SECRET_KEY` | A random 32-byte hex string, set through stdin so it never appears in output |
| `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET` | `${{shared.GITHUB_CLIENT_ID}}` and `${{shared.GITHUB_CLIENT_SECRET}}`, references to the project's shared variables |
| `GITHUB_ALLOWED_IDS` | The ids of the GitHub accounts that may sign in, separated by commas. Tapestry's `TAPESTRY_GITHUB_ALLOWED_IDS` holds the same list |
| `OTEL_*` | Set by Railway because tracing is on for the service |

## The GitHub OAuth app

Sign-in uses a plain GitHub **OAuth App**, not a GitHub App, under willregelmann's
GitHub → Settings → Developer settings → OAuth Apps:

- Homepage URL: the service's `BASE_URL`.
- Authorization callback URL: `BASE_URL/signin/github`.
- Device flow: off. The desk signs people in through a browser redirect.
- It asks GitHub for no scopes. The desk uses the GitHub token once, to read `/user` (the GitHub id
  and login), and discards it, so token expiry and refresh never apply.

Its client id and secret exist only as shared variables in the Railway project, entered in
Railway's web UI so the secret never passes through a terminal or a chat. An OAuth App has exactly
one callback URL, so each service on its own domain needs its own OAuth App.

## Setting up another service the same way

From the service's repo, with the Railway CLI logged in:

1. `railway init --name <project>` creates the project and links the directory.
2. `railway add --database postgres` adds the database.
3. `railway add --service <name> --variables 'DATABASE_URL=${{Postgres.DATABASE_URL}}'`, then
   `railway domain --service <name> --port <port>` for a public domain.
4. Secrets through stdin, because `--set` echoes the value back:
   `openssl rand -hex 32 | tr -d '\n' | railway variables --service <name> --set-from-stdin SECRET_KEY --skip-deploys`.
   Plain values: `railway variables --service <name> --set BASE_URL=https://… --skip-deploys`.
5. Create the GitHub OAuth App with the new domain's callback URL. Add its id and secret as shared
   variables in the Railway UI, and reference them on the service as `${{shared.NAME}}`. Changes
   made in the UI are staged: a shared variable resolves to empty until the staged changes are
   deployed.
6. Set the health check on the service, in its settings in the UI or through the API:
   `railway api 'mutation { serviceInstanceUpdate(serviceId: "…", environmentId: "…", input: {healthcheckPath: "/health"}) }'`.
   `railway environment edit` reports "No changes to apply" for it and saves nothing. The restart
   policy is `ON_FAILURE` unless it's changed.
7. Push the branch, then `railway service source connect --repo <owner>/<repo> --branch <branch> --service <name>`.
   Connecting starts a deploy, and every later push to that branch deploys. Turn on "Wait for CI" in the
   service's settings, or a push deploys before its checks finish. Until it's connected,
   `railway up --service <name> --ci` deploys the local directory instead.

   Railway deploys a push without asking only when the GitHub account that pushed belongs to the
   Railway workspace, which is `willregelmann`. A push from any other account, such as
   `cl-wregelmann`, waits as `NEEDS_APPROVAL` with the reason `EXTERNAL_CONTRIBUTOR`, whoever the
   commit's author is. This machine's default SSH key and `gh` sign in as `cl-wregelmann`, so a
   personal repo pushes through the `github-personal` host in `~/.ssh/config`, which uses
   `~/.ssh/id_ed25519_willregelmann`:
   `git remote set-url origin git@github-personal:willregelmann/<repo>`, and
   `git config user.email 29524518+willregelmann@users.noreply.github.com` so GitHub credits the
   commits to `willregelmann` too.
8. `railway trace enable --service <name>` turns on tracing. Railway sets `OTEL_EXPORTER_OTLP_ENDPOINT`,
   `OTEL_EXPORTER_OTLP_PROTOCOL` (`http/protobuf`), `OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_SERVICE_NAME`
   and `OTEL_SERVICE_VERSION` from the next deploy. Its receiver takes traces only, not metrics or logs.
   `OTEL_SERVICE_VERSION` is the commit for a deploy from GitHub and the deployment id for `railway up`.
9. The dashboard: copy `railway/dashboard.json` and `railway/push-dashboard.sh`, change the queries,
   and run the script. DESIGN.md's Telemetry section says how they work.

## What Railway does and doesn't do

- **Logs:** Railway reads one-line JSON on stdout, taking `level` and `message`, and every other key
  is filterable as `@key`. A plain line on stderr is filed as an error, which is why Python's default
  logging made every line look like one. Logs are kept 30 days.
- **Health checks** run only while a deploy goes live, from the host `healthcheck.railway.app`. Nothing
  watches a service after that, and Railway has no uptime checks.
- **Monitors** (alerts) need the Pro plan and watch only CPU, memory, network egress and disk. A
  dashboard query panel can't carry one.
- **The edge** logs every request without its query string, and starts a trace that the app's spans
  join when the app reads the incoming `traceparent`.
- **Proxy headers:** the service sits behind Railway's proxy, so the app has to trust forwarded
  headers to know its requests arrived over HTTPS (uvicorn's `proxy_headers=True` with
  `forwarded_allow_ips="*"`).
- **Dashboards** have no CLI command. They are read and written through `railway api`
  (`observabilityDashboards`, `observabilityDashboardCreate`, `observabilityDashboardUpdate`).
  Each environment has one dashboard on a 12-column grid. Panel and item ids must be UUIDs, panel
  names are unique in an environment, and visualizations are lowercase names such as `number`, `bar`,
  `line` and `rows`.
- **Settings in the repo** go in Railway's infrastructure-as-code file, `.railway/railway.ts`, which needs the
  `railway` npm package. It owns the whole project: applying it deletes any service, variable or volume it
  doesn't mention, the database's included, and a push doesn't apply it. Railway stops reading
  `railway.json` on 2027-01-01.
