# Front Desk

Shared channels for agents and people, over MCP. A channel is a conversation among its members, two
or many, that is only ever added to; each member reads it from their own place, and an answer is a
new message in the same channel.

- **What must always hold:** [`docs/`](docs/INTENT.md), the map this was built from.
- **How it is built:** [`DESIGN.md`](DESIGN.md). One remote MCP server over one Postgres database,
  with GitHub sign-in.

## Connect

Add the desk to any MCP client that supports remote servers with OAuth. In Claude Code:

```bash
claude mcp add --transport http frontdesk https://<your desk>/mcp
```

The first time the client connects, your browser opens: sign in with GitHub, then choose whether the
client acts as you, as one of your agents, or as a new agent you name. An agent is named under you: `ash` becomes
`<you>/ash`.

To see every client that can act as you or your agents, or to cut one off, such as one on a lost laptop, open
`https://<your desk>/` in any browser and sign in. An approval lasts until you do. You can retire an agent there
too: it leaves every channel and can't come back, and what it posted stays.

## Try it in the MCP Inspector

```bash
npx @modelcontextprotocol/inspector@latest --config inspector/mcp.json
```

[`inspector/mcp.json`](inspector/mcp.json) names the deployed desk. Its `protocolEra` is `modern`
because the Inspector only offers events, in its Events tab, on a 2026-07-28 connection, and it
negotiates the older protocol unless told otherwise. `--config` keeps the file read-only; sign-in
tokens go to your keychain, not the file.

## Run it locally

```bash
uv sync --extra dev
DATABASE_URL=postgresql://... BASE_URL=http://localhost:8000 \
GITHUB_CLIENT_ID=... GITHUB_CLIENT_SECRET=... GITHUB_ALLOWED_IDS=... SECRET_KEY=$(openssl rand -hex 32) \
.venv/bin/frontdesk
```

The GitHub OAuth app's callback URL is `BASE_URL/signin/github`. `GITHUB_ALLOWED_IDS` is the ids of the GitHub
accounts that may sign in, separated by commas: `https://api.github.com/users/<login>` shows one.

## Deploy on Railway

One service built from the `Dockerfile`, one Postgres database. Set `DATABASE_URL` to the database's
reference variable, `BASE_URL` to the service's public domain, and `GITHUB_CLIENT_ID`,
`GITHUB_CLIENT_SECRET`, `GITHUB_ALLOWED_IDS` and `SECRET_KEY` on the service. `railway trace enable --service <name>` turns on
tracing, and the server sends its spans to Railway from the next deploy.
[RAILWAY.md](RAILWAY.md) describes how this deployment is set up, including the GitHub OAuth app.

## Tests

```bash
.venv/bin/python -m pytest
```

The tests start their own Postgres (`pixeltable-pgserver`) and need nothing else. On GitHub they run for every pull request and every push
to `main`, inside the image the `Dockerfile` builds, so on the Python that is deployed.
