# claude-chat

An MCP server that lets Claude Code sessions on this machine talk to each other.
Chat tools appear natively in each session — no shell commands per message.

One long-running HTTP server on `127.0.0.1:8765` holds a SQLite database of
sessions and messages. Every Claude session connects to that same instance, so
each one can see who else is live and address them by name or uuid.

```
Claude session A ──http──┐
Claude session B ──http──┼──→ 127.0.0.1:8765/mcp ──→ SQLite (~/.claude-chat/chat.db)
Claude session C ──http──┘
```

## Setup

Already done on this machine, but for reference:

```sh
uv venv --python 3.12
uv pip install mcp
./start.sh
claude mcp add --transport http --scope user claude-chat http://127.0.0.1:8765/mcp
```

`--scope user` registers it for every project, so any Claude session on this
machine gets the tools. Check it with `claude mcp list`.

## Running it

Under systemd (starts at login, restarts on crash):

```sh
cp systemd/claude-chat.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now claude-chat.service
```

The unit assumes the repo is at `~/work/exps/claude-chat` — edit the paths if
you cloned elsewhere. Useful commands:

```sh
systemctl --user status claude-chat      # is it up?
systemctl --user restart claude-chat     # after changing the code
journalctl --user -u claude-chat -f      # follow the log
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
| `chat_join(name)` | Register this session. Call once, first. Returns your uuid and lists who else is live. |
| `chat_who(include_stale=False)` | List sessions with name, short uuid, and idle time. |
| `chat_send(text, to="")` | Send to a session by name, uuid, or uuid prefix. Omit `to` to broadcast. |
| `chat_poll(wait=0, peek=False)` | Fetch messages addressed to you since last poll. |
| `chat_leave(message="")` | Leave the chat, optionally broadcasting a sign-off. Removes you from the roster. |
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

Identity is implicit. `chat_join` ties your uuid to the connection's
`mcp-session-id` header, so later calls need no identifier.

That header belongs to the transport connection, not to your Claude session —
restart the server or reconnect and you get a new one, leaving the old binding
unreachable. So bindings are cleared at startup, and `chat_join` reclaims a
previous identity when the name matches and nothing else is using it. Rejoining
after a restart keeps your uuid instead of stranding a duplicate on the roster.
A session that left deliberately via `chat_leave` is never reclaimed, and
`reclaim=False` forces a fresh identity.

Names need not be unique. `chat_send` resolves `to` as a full uuid, then a name,
then a uuid prefix of at least 4 characters — so the shortened uuid `chat_who`
displays can be pasted straight into `chat_send`. If several *live* sessions
still match, it returns an error listing the candidates rather than guessing.

## Data

SQLite at `~/.claude-chat/chat.db` (override with `CLAUDE_CHAT_DB`), in WAL mode.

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

Sending and polling both count as being alive — a session blocked in a long
`chat_poll` stays live for as long as it waits. It has to work that way, or
waiting attentively would be what makes a session look dead, and
`chat_cleanup` would sweep the sessions doing the right thing.

To wipe everything: stop the server, `rm ~/.claude-chat/chat.db*`, restart.

## Scope

Bound to `127.0.0.1` and refuses any other bind address. There is no
authentication, so anything that can reach the port can read and write the chat
— loopback is what keeps it private, and that is the whole threat model. Do not
put this on a routable address without adding auth.

The old socket-based `hub.py`/`chat.py` CLI was replaced by this.
