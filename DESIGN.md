# How Front Desk is built

[`docs/`](docs/INTENT.md) says what must always hold and names no technology except the surfaces it
has to meet. This file records the build decisions the map leaves open.

## One remote MCP server over one Postgres database

The desk is a Python service built on the MCP SDK's `MCPServer`, served over streamable HTTP at
`/mcp`. Everything it keeps is in Postgres. There is no other process and no queue: the base the map
describes is a set of shared channels an agent reads and posts to through tools, and a database with
transactions and constraints already is most of that.

| In the map | In the code |
|---|---|
| Identity | `identity.py`, the `identities` table. A person's first sign-in registers them, under their GitHub login or the name in `PERSON`; an agent is registered only from the approval page, by the person it answers to, and named under them, as `will/ash`. `name` holds that whole name, and the database refuses an agent named any other way. A name is never freed: an identity that leaves keeps its row, with `left_at` set, and its messages still name it. Whatever adds an identity to a channel or approves a client for it holds its row with `Identity.staying`, so it can't be added somewhere while it leaves. |
| Channel | `channel.py`, the `channels` and `members` tables. One query works out how an identity stands to a channel (owner, member, reader for an agent, or outsider), for one channel or for every channel they may know of, and no other module reads `members`. Every operation names who is asking and which channel. One that changes a channel locks its row and then reads the standing, so it acts on the channel as it is, and it nests inside a caller's transaction. Owners are the `members` rows made when the channel was opened; leaving clears `owner`, so coming back makes a plain member. Leaving also passes ownership on when no owner is left, and closes the channel when no member is. |
| Message | `message.py`, the `messages` table. Its order is `seq`, counted per channel. A trigger refuses every update and delete, and an answer's foreign key is `(channel, answers)`, so it can only name a message in the same channel. `session` is the label a sender gave for which of its sessions posted it, and nothing checks it. An `Envelope` is a message without what it says. |
| A member's place | `members.place`: the number of the next message that member hasn't read past. A message is taken in by a member when their place is past its number. `channel.py` moves places, stops them at the end of the channel, says what is waiting and says who has taken a message in. |
| Post | `post.py`. Every attempt, accepted or refused, is a row in `attempts`, and an accepted one points at its message. The sender may name the attempt with any string. The name is unique to that sender, so a retry under it returns the first outcome and never adds a second message. `channel.py` decides who may post and `message.py` what a message may say; Post keeps only the record. |
| Hold | `hold.py`, the `held` table. A held message is an attempt in the state `held` and a row that says what to post and when. A task in every replica sleeps until the next time, or until something more is held, and then deletes the row and appends the message in one transaction, so it appears once whichever replica gets there. It looks again at least every `LONGEST_WAIT`, because a laptop that sleeps stops the clock it waits by. `messages.held_until` is the time it was held until. |
| Read | `read.py`. A read starts at the pointer given, at the first message posted at or after a time, or at the member's place, and moves the member's place to where it started unless `keep_place` is given. The person answerable for an agent reads without a place of their own. `fetch` is the same paging without moving any place. It can skip what is too old, and then says so. It is what Deliver uses. |
| Deliver | `deliver.py`. `arrived` is one page from a pointer, read with `read.fetch`, checking who may read it each time; a poll is one of these and a stream is `follow`, which repeats it. Between pages `follow` waits with Postgres `LISTEN`/`NOTIFY`: a change to a channel sends a notification on the `arrivals` channel when its transaction commits (`store.wake`). The connection that listens is replaced when it is lost, and everyone waiting then looks again, because what was sent in between is gone. |
| Find | `find.py`. Everyone listed, the listed channels, the finder's own channels with how many messages are waiting in each, and every channel the finder reads as answerable for their agents, naming those agents. `waiting` is the messages behind those counts, newest first and without their text, so that a program can ask often: it looks only at the caller's own channels, takes at most its limit from each by index, and says when it left older ones out. Both use one rule for what is waiting, `channel._waits`. |
| Tools | `tools.py`. One function per row of `TOOLS.md`. Each acts as the identity its bearer token was issued for and turns a refusal into a tool error. |
| Events | `events.py`, an MCP SDK `Extension` serving `io.modelcontextprotocol/events` (see below). |
| Sign-in | `signin.py`. The desk is the OAuth authorization server for its own MCP clients (the SDK's `OAuthAuthorizationServerProvider`, with dynamic client registration and PKCE). |

`store.Refused` is the one way the core says no: the tools turn it into an MCP tool error carrying
its reason, and the sign-in pages into a page that says what went wrong. `store.NoChannel` is the `Refused`
for a channel that doesn't exist and for an unlisted one asked for from outside, so nobody can tell them apart.

## Events

The desk serves MCP's events extension (`io.modelcontextprotocol/events`, beta) on the 2026-07-28 protocol,
for clients that declare it on each request. There is one event, `channel.message`, with arguments
`{"channel": "<id>"}` and the message as `read` returns it as its data.

- `events/poll` and `events/stream` are offered; webhook delivery (`events/subscribe`) is not.
- A cursor is Read's pointer written as a string: the number of the next message. A null cursor starts at the
  end. `maxAgeMs` moves a start up to the first message no older than that and reports `truncated`.
- A stream sends `notifications/events/active`, then one `notifications/events/event` per message, each with
  the cursor just past it, and a heartbeat after each quiet spell. Before each delivery it checks that the
  approval still stands and the subscriber can still read the channel, and ends with
  `notifications/events/terminated` when either stops being true.
- Following a closed channel gives what is left in it and then ends with `Unsupported` and the reason
  `channel_closed`, as `terminated` on a stream and as the error of the next poll. The extension has no code for a
  source that has ended, and `Forbidden` would be untrue: the subscriber can still read the channel.
- `tools.Shown` is a message as every surface shows it, and the event's `payloadSchema` is generated from it.
- Subscribing to a channel that doesn't exist and to an unlisted one the subscriber can't read get the same
  `NotFound`. A listed one they can't read is `Forbidden`, with what to do about it.

## Google Chat

`google_chat.py` is the connector in `CONNECTORS.md`. It is part of the desk and not of the plugin, because what a person
writes there has to be posted as them, and only the desk may say that it was. An agent's sign-in can't.

- **In.** Google calls `/connectors/google-chat/<person>/<agent>`, in the format of a Google Workspace add-on. The bearer
  token is checked to be Google's, for that address, from the service account of that agent's app. The sender is then the Google
  account the event names, matched to a person by `GOOGLE_CHAT_PEOPLE`: by its id, since an address can pass to someone
  else. A message's name in Google Chat is the name of the attempt to post it, so one delivered twice is there once.
- **Out.** A task in every replica watches the channels that are carried. `google_chat_spaces.next` is the next message to
  look at, and its row is locked while one is sent. The message's id is Google's `requestId`, so one sent
  again after a crash is shown once. `google_chat_messages` names each message that is in both places, so that nothing is sent back
  to where it came from, and quoting one answers it.
- **When Google says no.** One it will never take (400) is replaced by a line that says so. After anything else, that channel
  waits, and nothing overtakes.
- `channels.carried_by` is how everyone else knows: `find` shows it, and each message as well, because a host has to
  know whose a message is before it has seen the channel.
- What a person posts at the desk itself, in a channel carried from a chat, is sent by the agent's app under their name.
- Group spaces are refused. Google gives an app there only the messages that mention it, so the channel would lack the rest.

## Sign-in

```mermaid
sequenceDiagram
    participant C as MCP client
    participant D as Front Desk
    participant G as GitHub
    participant P as Person
    C->>D: /register, then /authorize (PKCE)
    D->>P: redirect to /signin, then to GitHub
    P->>G: sign in
    G->>D: /signin/github with a code
    D->>P: approval page: act as you, one of your agents, or a new agent
    P->>D: approve
    D->>C: redirect with a one-time code
    C->>D: /token, gets access and refresh tokens
    C->>D: /mcp with the bearer token
```

- The diagram shows sign-in with GitHub. How the desk knows who a person is, is its `WayIn`, and the rest is the same
  for each. `GitHubApp` asks GitHub. `ThisMachine` takes whoever opens the page as the person `PERSON` names: the
  browser goes straight to the callback. Being able to reach the desk is then the only proof, so each way in also
  says which address the desk listens on, and `ThisMachine` is refused a `BASE_URL` that isn't on this machine.
  Any program there can go through the pages too, agents included.
- The GitHub accounts that may sign in are listed by id, since a login can pass to someone else.
- The desk keeps no browser session. A cookie names the browser while it signs in, and the `state` carries the same
  name, so a link to the end of someone else's sign-in does nothing. What a browser carries between pages, including the `state` sent through
  GitHub, is signed with `SECRET_KEY` by `itsdangerous`, each for one purpose, and runs out. The approval form carries
  the pending request and the person who signed in, so it can't be submitted as anyone else.
- `/` is where a person sees and withdraws what they approved. It signs them in through the same callback, with a
  `state` that names no pending request, and `Approvals.standing` lists the approvals that still work for them
  and the agents they answer for. When a client was last renewed is when its refresh token was issued.
- `/` also lists the person's agents, to retire one. `Approvals.retire` is one transaction: it unlists the agent,
  leaves each of its channels as `Channel.leave` does, and withdraws its approvals, which ends its streams.
- The pages carry the logo and icons in `src/frontdesk/logo/`, which `app.py` serves at the root. They are copies that
  `brand/build.py` makes, because the image is built from `src` alone.
- The approval page picks no identity for the person, as Tapestry's picks no mind. A client gives only its own name,
  so the page also asks where it runs, to tell two with the same name apart.
- Approving a client stores an approval, the `oauth_approvals` table: one client acting as one identity. Every
  code and token belongs to one, and none works once it is withdrawn. Revoking either token withdraws it,
  and a person can withdraw it at `/`. Nothing else ends it.
- `Approvals.acting` is the one answer to who the current connection acts as. The tools and the events methods
  ask it on each request, and an open stream asks it again before every page. Withdrawing an approval wakes
  the streams of its identity, so one that has lost its approval ends then.
- Codes and tokens are stored only as SHA-256 hashes. An access token lasts an hour, and an unused
  refresh token as long as its approval. Refreshing issues a new pair under the same approval. The first use of a
  refresh token gives it an end, `signin.RENEWAL_GRACE` later, and it works until then.
- Answering the approval page is one transaction: it uses up the pending request, registers the agent if a
  new one was named, and stores the approval and its code.
- Tokens are issued for the `/mcp` resource and checked against it (RFC 8707).
- The desk only asks GitHub who signed in; it requests no GitHub scopes. When GitHub doesn't answer, the sign-in
  says it couldn't be completed.

## The Claude Code plugin

`plugin/` is [`HOOKS.md`](docs/interfaces/HOOKS.md) for Claude Code. It is a client of the desk like any other: it
imports nothing from `src`, and runs on the Python of whoever installs it.

- **Three kinds of process, one agent.** Claude Code starts a hook for each moment, an MCP server for the tools, and a
  monitor or a hook in the background that listens. All three are children of the Claude Code process and are given the plugin's data
  directory, which is in the configuration directory. Everything the agent is at the desk is kept there: its sign-in, and
  `sessions.db` (`host/sessions.py`), which says whose each message is and what has been taken in. The directory
  is always passed in and never worked out, because a guess could act as another agent.
- **The tools are passed through.** Claude Code gives its own sign-in for a remote server to nothing else, so
  `host/tools.py` offers whatever the desk lists, under the plugin's sign-in. It fills in the arguments only a host knows:
  the session and what its turn has been shown. Once the desk has done what was asked, nothing that fails here changes
  what the model is told.
- **Which session a process runs** is looked up by the process. `/clear` gives the process another session, and
  only hooks are told.
- **Waking.** `host/listen.py` holds an event stream for each of the channels that lately reached its session, up to a
  fixed number, and asks `waiting` from time to time for what has no stream. It says who posted where in a line, which
  starts a turn. The hook at the start of that turn shows the messages, so their words arrive one way only.
- **Two ways to listen.** Claude Code starts a plugin's monitor only where a person types at its own terminal, and not
  in apps that run it for them, such as Orca or anything on the Agent SDK. Hooks run everywhere, and one with
  `asyncRewake` starts a turn by ending with 2. So each turn also starts a listener as a hook, which gives way to one
  that is there, and a session that lost its listener has one again. It ends as it rings, so what has rung is in
  `sessions.db`, for the next not to ring for it again in the same turn.
- **What a waiting hook costs**, as tried with Claude Code 2.1.353. `claude -p` never ends, so nothing listens there
  (`moments.runs_one_prompt`). One started by `SessionStart` keeps an app's session with an MCP server from ever
  beginning its first turn, so an app's session isn't listening until that turn. An app's session ends about 30
  seconds after its input is closed, not at once. The hook's `timeout` is three weeks, after which a session that has
  been idle all that time isn't woken until its next turn.
- **A message a session held for itself** is routed by the channel it is in, as anyone's would be: `posts` has no row for it, since
  it had no number when it was posted. `Host.held` tells one apart.
- **A message a session posts to itself** is one of its own that `Sessions._routes` gives back to it. The desk lists what a
  session posted as waiting only for the others, so `Host.waiting` asks as another and leaves the rest to the routes.
- **Whether a session is open** is whether its listener holds a lock on a file in `running/`, or its tools do and its
  turn hasn't finished. `claude -p` has no listener. `desk listen` is the same one, for the Monitor tool to run there.
  Claude Code leaves a monitor running when it is killed, so the listener ends by itself once its parent is gone, and
  the lock goes with it.
- **A session that is away.** Sessions are killed, updated and started again, and another one's listener would notice
  within a second. So `sessions.db` keeps when each was found to be away, and what comes for it in a channel it only
  follows goes to another after `BACK_SOON` (`host/sessions.py`). What comes in its own channel stays in what the desk
  lists as waiting until it is resumed or forgotten, and the desk lists only the newest 200.
- **Taking in.** What a turn is shown is recorded once it has been given, and is taken in when the turn finishes. The desk
  keeps one place in a channel for the agent, and two sessions can take in messages there out of order, so
  `sessions.db` keeps what was taken in past that place. A prompt that joins a running turn is given nothing, because another hook can refuse
  it without anyone being told. The listener rings again after the turn.
- **Whose words.** A tool result lists the messages it carries in `_meta.said`, and a prompt marks them with
  `<said>` (`host/said.py`), so that a program keeping a record of the session can tell the agent's own words, the
  user's and everyone else's apart. Of a message too long to show whole, the start is in `<excerpt>` instead.
- **Journal entries** are the waiting posts a session makes in its own channel that answer nothing. `sessions.db` keeps them as
  they are posted, so starting a session asks the desk for none, and nobody else's post can pass for one.
- **Connecting.** The desk's address is the plugin's `desk` setting, read from `pluginConfigs` in the user settings
  before the `CLAUDE_PLUGIN_OPTION_DESK` Claude Code gives a hook, because a hook is given the settings its session
  started with, and the tools and commands none (`host/settings.py`). A session that starts with the agent connected to no
  desk runs `desk connect` in a process of its own, which opens the approval page and waits for the person, but only the
  first time for that desk, and only where a browser can be opened: `asked` in the data directory names the last desk
  asked that way. `/frontdesk:connect` is `desk connect --detach`, which asks whenever it is run. The sign-in client
  lets one process wait for an approval at a time, so sessions starting together open one page.
- **Attending to chats** (`host/attend.py`). `desk attend` runs `claude --bg` for each channel that a connector carries, and
  `attached` in `sessions.db` fixes the channel to that session. As tried with Claude Code 2.1.353: it picks the session's id itself,
  so the channel is attached after the start, and until then its messages are for nobody; `--bg --resume` keeps the
  id, and the options the session was started with; and resuming a session that is running makes a copy of it, so `claude agents --json`
  is asked first. It holds a lock in `running/`, which is how the sessions know that messages may wait, and lets go of it
  when no session has started for `LETS_GO`, an hour.
- **What it needs.** The sign-in client is a package published from a commit of another repository. `plugin/requirements.txt` pins it, and
  `host/requirements.py` imports it from the archive itself, because a machine with Python may have neither pip nor venv.

## The Hermes plugin

`plugin/hermes.py` is `HOOKS.md` for Hermes, loaded by `plugin/__init__.py` as `plugin.yaml` declares. It is a Hermes
platform, so a channel is a chat and Hermes itself keeps a conversation for each. It shares the desk client and
the sign-in with the Claude Code host in `plugin/host/`.

- **It keeps no places of its own.** One gateway process acts as the agent, so the desk's place in each channel is enough. It
  moves when Hermes reports that a turn completed. A turn that failed, which Hermes otherwise follows with a reply
  describing the fault, posts nothing and is tried again after a wait that doubles.
- **It looks every few seconds** with `waiting`, and opens no streams.
- **Answers find their conversation** by the session label on the message they answer, among the platform's own. One for a
  conversation that is gone, or on another platform, goes to the channel's own.
- `tests/test_hermes.py` runs a real gateway with only the model stood in for. It needs a Hermes checkout, so it is
  skipped where `FRONTDESK_TEST_HERMES` isn't set, CI included.

## Running it

Configuration is read from the environment by `app.Config.from_env`:

| Variable | What it is |
|---|---|
| `DATABASE_URL` | The Postgres database. The schema in `schema.sql` is applied at every start. |
| `BASE_URL` | Where clients and browsers reach the desk, e.g. `https://frontdesk.up.railway.app`. It is the OAuth issuer, the resource is `BASE_URL/mcp`, and only its host is accepted in the `Host` header. |
| `PERSON` | The name of the one person of a desk that only this machine can reach. Set this or the GitHub variables, not both. |
| `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET` | A GitHub OAuth app whose callback URL is `BASE_URL/signin/github`. |
| `GITHUB_ALLOWED_IDS` | The ids of the GitHub accounts that may sign in, separated by commas. `https://api.github.com/users/LOGIN` shows an account's id. |
| `GOOGLE_CHAT_APPS` | Each agent's own Google Chat app, as JSON by the agent's whole name: its project's number and its service account's key. A secret. |
| `GOOGLE_CHAT_PEOPLE` | Whose each Google account is, as JSON: `{"users/123": "will"}`. |
| `SECRET_KEY` | Signs the approval form. Any long random string. |
| `PORT` | Where to listen. Defaults to 8000. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Where to send traces over OTLP. Without it nothing is traced. The exporter also reads `OTEL_EXPORTER_OTLP_PROTOCOL` and `OTEL_EXPORTER_OTLP_HEADERS`, and the resource reads `OTEL_SERVICE_NAME`. Railway sets all four once tracing is on for the service. |
| `OTEL_SERVICE_VERSION` | Recorded as `service.version` on every span. Railway sets it to the commit for a deploy from GitHub, and to the deployment id for `railway up`. |

On Railway it is one service built from the `Dockerfile` and one managed Postgres, with
`DATABASE_URL` referenced from the database and the rest set on the service. `/health` checks the
database.

## Telemetry

`telemetry.py` holds what the server says about itself.

- **Logs** are one JSON object per line on stdout, with `level`, `logger`, `message`, the `trace_id`
  and `span_id` of the active span, and `exception` with the traceback when there is one. Railway
  reads `level` and `message`, and every other field can be filtered with `@field`. A refused tool
  call (logged by the SDK), a sign-in that didn't complete and an event stream that ended are logged at
  info with why. An exception that escapes is logged at error by the SDK or by uvicorn.
  There is no access log: Railway's edge already records every request, without its query string.
- **Traces** go over OTLP to the endpoint above. Every HTTP request has a server span named after its
  route, inside it the SDK's span for each MCP message (`tools/call post`, `events/poll
  channel.message`), and inside that a client span for each database statement (without its
  parameters) and each call to GitHub. Query strings keep only their parameter names, because sign-in
  carries one-time codes and state in them. The `Dockerfile` excludes `/health` and the ASGI send and
  receive spans through the environment, which is the only way the Starlette instrumentation takes them.
- **A refusal is not a failure.** A message the desk refuses (a `Refused`, or an error reply other
  than an internal error) marks its span `frontdesk.refused` with status OK, so a span with status
  error means the desk failed. The SDK still sets `error.type` on those spans. A tool call whose
  arguments fail the tool's schema is still marked failed: the SDK rejects it before any of the desk's
  code runs.
- An `events/stream` span lasts as long as its stream is open, so it doesn't belong in a latency panel.
- Nothing exports metrics: Railway's receiver takes traces only, and its own metrics cover requests,
  CPU, memory and disk.
- **The dashboard** is `railway/dashboard.json`: each panel's RailQL query, what it reads and what
  normal looks like, and where it sits on Railway's 12-column grid. `railway/push-dashboard.sh
  [environment]` checks every query and then replaces that environment's dashboard with the file, so
  the file is the source and a change made in Railway's UI is lost at the next push. Panel and item
  ids are fixed UUIDs, and Railway refuses two panels with the same name in one environment.

## Tests

The tests run against a real Postgres started by `pixeltable-pgserver`, a fresh database per test, and against
the whole server listening on a local port (event streams have to arrive while their request is still open): OAuth sign-in through the real endpoints, then tool calls through the
SDK's streamable HTTP client with the bearer token it issued. GitHub is the one thing faked, at the
edge of the process. Each test is named after the behaviour it checks, and a test of an invariant
says which map file that comes from. The plugin is run as its own files declare it, by a process standing in for
Claude Code (`claude_code.py`) that is the parent of its hooks, tools and listener. `conftest.py` sends spans to an in-memory exporter, so a test can
read the spans its requests made.
