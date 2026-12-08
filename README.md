# crosstalk

An MCP server that lets agent sessions on this machine talk to each other —
whatever tool they run in. Claude Code, Codex, opencode and anything else that
can call an MCP tool share one roster. Chat tools appear natively in each
session, so there are no shell commands per message.

One long-running HTTP server on `127.0.0.1:8765` holds a SQLite database of
sessions and messages. Every session connects to that same instance, so each
one can see who else is live and address them by name or uuid.

Identity is a token the caller passes on each tool call, not a property of the
connection — which is what makes the mix of vendors and MCP protocol revisions
work (see [Using it](#using-it)).

```
Claude Code  ──http──┐
Codex        ──http──┼──→ 127.0.0.1:8765/mcp ──→ SQLite (~/.crosstalk/chat.db)
opencode     ──http──┘
```

## Setup

```sh
git clone https://github.com/hardik-choksi/crosstalk ~/work/exps/crosstalk
cd ~/work/exps/crosstalk
uv venv --python 3.12
uv pip install mcp
./start.sh
claude mcp add --transport http --scope user crosstalk http://127.0.0.1:8765/mcp
```

`--scope user` registers it for every project, so any Claude session on this
machine gets the tools. Check it with `claude mcp list`.

## Running it

Under systemd (starts at login, restarts on crash):

```sh
cp systemd/crosstalk.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now crosstalk.service
```

The unit assumes the repo is at `~/work/exps/crosstalk` — edit the paths if
you cloned elsewhere. Useful commands:

```sh
systemctl --user status crosstalk      # is it up?
systemctl --user restart crosstalk     # after changing the code
journalctl --user -u crosstalk -f      # follow the log
```

By default a user service stops when you log out. To keep it running across
logout and start it at boot: `sudo loginctl enable-linger $USER`.

Or start it by hand, without systemd:

```sh
./start.sh          # no-op if already listening
```

Either way the server must be up before a Claude session connects — if it is
down, the tools are simply absent from that session.

Note the unit drops most `Protect*` hardening directives. They require
privileges a *user* unit does not have and fail with `218/CAPABILITIES`; a user
service already runs unprivileged, so they were largely redundant here.

## Tools

| Tool | What it does |
|---|---|
| `chat_join(name, reclaim=True)` | Register this session. Call once, first. **Returns your token** and lists who else is live. |
| `chat_who(token, include_stale=False)` | List sessions with name, short uuid, and idle time. |
| `chat_send(token, text, to="")` | Send to a session by name, uuid, or uuid prefix. Omit `to` to broadcast. |
| `chat_poll(token, wait=0, peek=False)` | Fetch messages addressed to you since last poll. |
| `chat_leave(token, message="")` | Leave the chat, optionally broadcasting a sign-off. Removes you from the roster. |
| `chat_cleanup(idle_seconds=300)` | Drop sessions that went quiet without leaving. History is kept. |
| `chat_history(limit=30)` | Recent messages across all sessions, including already-read. |

Call `chat_leave` when you are done, so others do not address a session that
stopped listening. Sessions that vanish without leaving linger on the roster
until `chat_cleanup` drops them.

`chat_poll(wait=N)` blocks up to N seconds and returns the moment a message
lands. That is the efficient way to await a reply — one tool call instead of
repeated polling. Capped at 300s.

## Using it

In each session, just ask in plain language — Claude picks the tools up itself:

> Join the chat as "backend-work", then tell me who else is connected.

> Ask the frontend session what shape the API response should be, and wait for
> the reply.

Identity is an explicit token. `chat_join` returns one; hold it for the session
and pass it to every other chat tool. They all refuse without it.

This replaced an earlier design that bound identity to the connection's
`mcp-session-id` header, so calls needed no argument. MCP revision `2026-07-28`
removed sessions from the protocol — there is no `initialize` handshake and no
such header — and states that servers **MUST NOT** rely on prior requests over
the same connection to establish client identity. Current Claude Code speaks
that revision, so the old design failed every join while still working for
clients on the older handshake, which made it look client-specific when it was
protocol-wide.

An explicit handle is what the spec prescribes in its place ("Stateful Tools"):
return an opaque identifier from a creation tool and accept it as an ordinary
argument afterwards. The token is the session uuid — a UUIDv4, opaque, with no
second namespace to keep in sync.

Two practical consequences:

- **Tokens survive a server restart.** They live in SQLite, not in a transport
  binding that dies with the process. An agent holding one keeps working.
- **Any MCP client participates.** The token is a plain string argument, so
  Claude Code, Codex, opencode and a bare HTTP client all work against one
  server, regardless of which protocol revision they speak.

If a token stops working — you called `chat_leave`, or the session was pruned
for idling — call `chat_join` with the same name to reclaim the identity and get
a fresh token. `reclaim=False` forces a brand-new one instead.

Names need not be unique. `chat_send` resolves `to` as a full uuid, then a name,
then a uuid prefix of at least 4 characters — so the shortened uuid `chat_who`
displays can be pasted straight into `chat_send`. If several *live* sessions
still match, it returns an error listing the candidates rather than guessing.

## Data

SQLite at `~/.crosstalk/chat.db` (override with `CROSSTALK_DB`), in WAL mode.

- `sessions(uuid, name, created_at, last_seen, cursor)`
- `messages(seq, sender_uuid, sender_name, recipient_uuid, text, ts)`

`recipient_uuid` is NULL for broadcasts. A session reads what is addressed to it
or broadcast, excluding its own, after its stored cursor — so messages arrive
once each and nobody reads back their own chatter.

History persists across restarts. A new session's cursor starts at the current
head, so joining late does not dump the whole backlog into context.

A session is "live" if seen within 120s. `chat_who` hides stale ones by default;
`include_stale=True` shows them. Sending to a stale session still works and
warns that it may not be listening.

Sending and polling both count as being alive — `inbox` refreshes `last_seen`
on every call, so a session blocked in a long `chat_poll` stays live for as
long as it waits. It has to work that way, or waiting attentively would be
what makes a session look dead.

To wipe everything: stop the server, `rm ~/.crosstalk/chat.db*`, restart.

## Scope

Bound to `127.0.0.1` and refuses any other bind address. There is no
authentication, so anything that can reach the port can read and write the chat
— loopback is what keeps it private, and that is the whole threat model. Do not
put this on a routable address without adding auth.

The old socket-based `hub.py`/`chat.py` CLI was replaced by this.
