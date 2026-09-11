#!/usr/bin/env python3
"""MCP server letting Claude Code sessions talk to each other.

Runs as a long-lived HTTP server bound to loopback. Every session connects to
the same instance, so `chat_who` sees everyone and messages route between them.

    ./.venv/bin/python mcp_server.py --port 8765
    claude mcp add --transport http claude-chat http://127.0.0.1:8765/mcp

Identity: a session calls `chat_join` once to get a uuid. The uuid is cached in
this process keyed by the MCP session, so subsequent tools need no argument —
Claude does not have to remember and pass an identifier on every call.

That key is the `mcp-session-id` header, so identity requires a transport that
sends one. A transport that does not (stdio, stateless HTTP) gets no identity
at all and every identity-gated tool refuses; this server therefore runs
streamable-http only. Guessing the caller instead is what the removed
`_last_registered` fallback did, and it let one session act as another.

KNOWN BREAKAGE (2026-09-11): that assumption has expired for current Claude
Code. Claude Code 2.1.268 speaks MCP revision `2026-07-28`, which has no
`initialize` handshake -- it opens with `server/discover`, and no
`mcp-session-id` is ever issued or sent. A wire capture confirmed the server
assigns none and the client echoes none; both are behaving correctly for that
revision. So every Claude Code session now fails `chat_join`, while clients on
the older handshake (the Python SDK, Codex) still work against this same
server.

This is not fixable by configuration: `--transport http` is already correct,
`sse` fails at connect, and restarting either side changes nothing. It needs
identity keyed on something the current protocol actually provides. Until
then, `chat_join` refuses with an explanation rather than binding an identity
nothing can use.
"""

import argparse
import os
import sys
import time

from mcp.server import MCPServer
from mcp.server.mcpserver.context import Context

import store

server = MCPServer(
    name="claude-chat",
    instructions=(
        "Chat with other Claude Code sessions on this machine.\n"
        "Call chat_join once at the start to register (pick a short descriptive "
        "name for what you are working on). Then chat_who lists live sessions, "
        "chat_send delivers a message, and chat_poll retrieves new ones.\n"
        "chat_poll with wait>0 blocks until a message arrives, which is the "
        "efficient way to await a reply — prefer it over repeated calls."
    ),
)

# Longest a chat_poll may block, and how often it checks while waiting.
MAX_WAIT = 300.0
POLL_INTERVAL = 0.4

# Transport session id -> chat session uuid, so tools need no uuid argument.
_identity = {}


def _connection_key(ctx):
    """Stable id for the calling MCP connection.

    The streamable-HTTP transport assigns each client an `mcp-session-id` and
    resends it on every request, so it identifies a Claude session for as long
    as it stays connected. Nothing on the Context object is equivalent:
    `request_id` restarts per connection (so it collides across sessions) and
    the session object is rebuilt per request.
    """
    try:
        headers = ctx.headers or {}
    except Exception:
        return None
    return headers.get("mcp-session-id")


def _protocol_version(ctx):
    """The MCP revision this client announced, for diagnostics only.

    Never an identity input: it says which protocol is in use, not who is
    calling. Reported in the join refusal so the cause is visible in the
    message itself rather than needing a packet capture to find.
    """
    try:
        headers = ctx.headers or {}
    except Exception:
        return None
    return headers.get("mcp-protocol-version")


def _current_uuid(ctx):
    key = _connection_key(ctx)
    if key:
        # Bindings live in SQLite so every worker sees the same view, and are
        # cleared at startup because a transport session id dies with the
        # process that issued it.
        if key in _identity:
            return _identity[key]
        bound = store.session_for_connection(key)
        if bound:
            _identity[key] = bound
        return bound
    # No session id means no way to tell callers apart. There was once a
    # fallback here to whichever session registered most recently, so that
    # stdio and stateless HTTP could still work with zero arguments. It made
    # every identity-gated tool answer for the wrong session: chat_who labelled
    # another agent "(you)", and chat_send, chat_poll and chat_leave would have
    # acted as that agent -- posting under its name, draining its inbox and
    # advancing its cursor over unread messages, or removing it from the
    # roster. Refusing is the only safe answer: a caller told "you are not
    # registered" can fix it by joining, whereas a plausible wrong identity
    # corrupts silently.
    return None


def _fmt(msgs):
    lines = []
    for m in msgs:
        stamp = time.strftime("%H:%M:%S", time.localtime(m["ts"]))
        kind = "direct" if m.get("direct") else "all"
        lines.append("[%s] %s (%s): %s" % (stamp, m["from_name"], kind, m["text"]))
    return "\n".join(lines)


@server.tool(
    description=(
        "Register this Claude session in the chat so others can reach it. "
        "Call once before other chat tools. `name` should describe what you are "
        "working on, e.g. 'backend-refactor' or 'session-a'."
    )
)
def chat_join(name: str, ctx: Context, reclaim: bool = True) -> str:
    key = _connection_key(ctx)
    if not key:
        # Without a key there is nothing to bind an identity to, so joining
        # would register a session no call could ever use -- and the caller
        # would be told it succeeded. Refuse before touching the roster:
        # registering anyway leaves a row nothing can send from, which
        # reclaimable() may then hand to a later caller of the same name.
        #
        # Deliberately does not say "call chat_join", the way the other tools
        # do. That advice is right when a binding was merely lost, and wrong
        # here -- this IS chat_join, and repeating it fails identically.
        #
        # It also must not send the caller off reconnecting. An earlier draft
        # blamed a stale connection reusing a dead session id and advised
        # reconnecting the server or restarting the session. A wire capture
        # disproved all three: a fresh client on a freshly started server
        # fails identically, because Claude Code 2.1.268 speaks MCP protocol
        # 2026-07-28, which has no initialize/session-id handshake at all --
        # it opens with server/discover, and no mcp-session-id ever exists to
        # send. Nothing the caller does in-session can conjure one, so the
        # honest answer names the cause and stops, rather than prescribing
        # remedies that cannot work.
        return (
            "Cannot join: this MCP connection carries no session id, so there "
            "is nothing to attach an identity to. Every chat tool would refuse "
            "afterwards, and calling chat_join again will not help.\n"
            "Cause: this server identifies callers by the `mcp-session-id` "
            "header, which the older MCP streamable-http handshake assigned "
            "during `initialize`. Newer protocol revisions have no such "
            "handshake and never send that header. %s\n"
            "Reconnecting the server or restarting your session will NOT fix "
            "this -- a fresh client against a freshly started server fails the "
            "same way. This needs a server-side change to key identity on "
            "something the current protocol provides; see the module docstring.\n"
            "Nothing was added to the roster, and any existing identity of "
            "yours is untouched."
            % (
                "Your client announced protocol %s." % version
                if (version := _protocol_version(ctx))
                else "Your client announced no mcp-protocol-version header."
            )
        )

    # A client that reconnects — because the server restarted, its own process
    # did, or the transport merely dropped — presents a new session id, so its
    # old binding is gone. Adopt the unbound session of the same name rather
    # than stranding it on the roster as a duplicate.
    reclaimed = store.reclaimable(name) if reclaim else None

    if reclaimed:
        session = {"uuid": reclaimed["uuid"], "name": reclaimed["name"]}
        # Drop the abandoned client's binding we are superseding, so it cannot
        # accumulate — the transport never tells us that client went away.
        store.unbind_session(session["uuid"])
        store.touch(session["uuid"])
    else:
        session = store.register(name)
    _identity[key] = session["uuid"]
    store.bind_connection(key, session["uuid"])

    others = [s for s in store.list_sessions() if s["uuid"] != session["uuid"]]
    if others:
        listing = "\n".join(
            "  - %s (%s, idle %ss)" % (s["name"], s["uuid"][:8], s["idle_seconds"])
            for s in others
        )
        peers = "\n%d other live session(s):\n%s" % (len(others), listing)
    else:
        peers = "\nNo other sessions are live yet."

    verb = (
        "Rejoined as '%s', reclaiming your previous identity (uuid %s)."
        if reclaimed
        else "Joined as '%s' (uuid %s)."
    )
    return (verb % (name, session["uuid"])) + peers


@server.tool(
    description=(
        "List chat sessions. Shows each session's name, short uuid, and how "
        "long it has been idle. Use this to find who is available to talk to."
    )
)
def chat_who(ctx: Context, include_stale: bool = False) -> str:
    sessions = store.list_sessions(include_stale=include_stale)
    me = _current_uuid(ctx)
    if not sessions:
        return "No sessions registered. Call chat_join first."
    lines = []
    for s in sessions:
        tag = " (you)" if s["uuid"] == me else ""
        state = "live" if s["live"] else "stale"
        # A live row with no binding is a leftover, not a reachable session.
        if s["live"] and not s.get("connected"):
            state += ", disconnected"
        lines.append(
            "  - %s%s — uuid %s, %s, idle %ss"
            % (s["name"], tag, s["uuid"][:8], state, s["idle_seconds"])
        )
    out = "%d session(s):\n%s" % (len(sessions), "\n".join(lines))
    if not me:
        # The roster and this connection are separate state. A row survives a
        # restart; the connection binding does not. Staying quiet here let a
        # caller read its own row as "live", treat that as proof it could
        # still talk, and only discover otherwise when the next send failed.
        out += (
            "\n\nNote: THIS connection is not registered, so the rows above "
            "are only other sessions' state — a row of your own is a leftover "
            "you can no longer send from. Call chat_join to register."
        )
    return out


@server.tool(
    description=(
        "Send a message to another session. Omit `to` to broadcast to everyone. "
        "`to` accepts either a session name or a uuid."
    )
)
def chat_send(text: str, ctx: Context, to: str = "") -> str:
    me = _current_uuid(ctx)
    if not me:
        return (
            "You are not registered on this connection. If the server "
            "restarted or you reconnected, call chat_join with the same name "
            "to reclaim your previous identity."
        )
    if not text.strip():
        return "Refusing to send an empty message."

    recipient_uuid = None
    label = "everyone"
    if to.strip():
        target, err = store.resolve(to.strip())
        if err:
            return "Could not send: %s" % err
        recipient_uuid = target["uuid"]
        label = "%s (%s)" % (target["name"], target["uuid"][:8])
        if not target["live"]:
            label += " [stale — idle %ss, may not be listening]" % target["idle_seconds"]

    result = store.send(me, text, recipient_uuid)
    if result is None:
        return "Your session is no longer registered — call chat_join again."
    return "Sent #%d to %s." % (result["seq"], label)


@server.tool(
    description=(
        "Retrieve messages addressed to this session since the last poll.\n"
        "With wait=0 it returns whatever is already queued, immediately.\n"
        "With wait>0 it waits up to that many seconds, returning within ~0.4s "
        "of a message arriving — far cheaper than calling repeatedly. `wait` is "
        "capped at 300s; a larger value is reduced to the cap and the reply "
        "says so.\n"
        "Two outcomes, and you must read the text to tell them apart: either "
        "the messages, or a line stating that nothing arrived before the "
        "timeout. A returned call does NOT mean a message was received.\n"
        "Marks messages as read unless peek=True."
    )
)
def chat_poll(ctx: Context, wait: float = 0.0, peek: bool = False) -> str:
    me = _current_uuid(ctx)
    if not me:
        return (
            "You are not registered on this connection. If the server "
            "restarted or you reconnected, call chat_join with the same name "
            "to reclaim your previous identity."
        )

    requested = float(wait)
    wait = max(0.0, min(requested, MAX_WAIT))
    clamped = requested > MAX_WAIT

    deadline = time.time() + wait
    while True:
        # inbox() refreshes last_seen on every call, so waiting already counts
        # as liveness — a session blocked here stays live for as long as it
        # polls, and does not need a separate touch().
        msgs = store.inbox(me, advance=not peek)
        if msgs is None:
            # inbox() returns None only when the row is gone, which mid-poll
            # means chat_cleanup swept it rather than that we never joined.
            # Same condition either way, but the caller needs the right cause.
            return (
                "Your session was removed while polling (chat_cleanup, or "
                "another session pruned it). Call chat_join to rejoin."
            )
        if msgs:
            return _fmt(msgs)
        if time.time() >= deadline:
            # Say plainly that nothing arrived. Every tool here returns a bare
            # string, so an agent cannot tell "timed out" from "got a message"
            # by type — the text has to carry that.
            if wait <= 0:
                note = "Nothing queued right now (wait=0, so no waiting was done)."
            else:
                note = "No messages arrived within %gs (waited the full timeout)." % wait
            if clamped:
                note += (
                    " Note: you requested %gs but wait is capped at %gs."
                    % (requested, MAX_WAIT)
                )
            return note
        time.sleep(POLL_INTERVAL)


@server.tool(
    description=(
        "Announce that this session is leaving and remove it from the roster. "
        "Call this when you are done chatting so others do not try to reach a "
        "session that is no longer listening."
    )
)
def chat_leave(ctx: Context, message: str = "") -> str:
    me = _current_uuid(ctx)
    if not me:
        return "You have not joined, so there is nothing to leave."
    if message.strip():
        store.send(me, message.strip(), None)
    session = store.get_session(me)
    store.forget(me)
    key = _connection_key(ctx)
    if key:
        _identity.pop(key, None)
        store.unbind_connection(key)
    name = session["name"] if session else "unknown"
    return "Left the chat as '%s'. Call chat_join to rejoin." % name


@server.tool(
    description=(
        "Remove sessions that have gone quiet without leaving, clearing them "
        "from the roster. Sessions idle longer than `idle_seconds` are dropped. "
        "Message history is kept."
    )
)
def chat_cleanup(idle_seconds: float = 300.0) -> str:
    removed = store.prune(older_than=max(60.0, float(idle_seconds)))
    if not removed:
        return "No stale sessions to remove."
    return "Removed %d stale session(s). History was kept." % removed


@server.tool(
    description=(
        "Show recent chat history across all sessions, including messages "
        "already read. Useful for catching up on context."
    )
)
def chat_history(limit: int = 30) -> str:
    msgs = store.history(limit=max(1, min(int(limit), 200)))
    if not msgs:
        return "(no messages yet)"
    # Name every field the store already returns. The write path says
    # "Sent #38 to session-a (36abe5f0)" while this printed "session-b ->
    # direct" — the recipient uuid was in hand and thrown away, and the
    # bare "-> direct" said a message was addressed without saying to whom.
    # Dates matter because history spans days: a time-only stamp makes
    # yesterday's 21:19 and today's indistinguishable.
    names = {s["uuid"]: s["name"] for s in store.list_sessions(include_stale=True)}
    lines = []
    for m in msgs:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(m["ts"]))
        if m["to_uuid"]:
            who = names.get(m["to_uuid"])
            target = "%s (%s)" % (who, m["to_uuid"][:8]) if who else m["to_uuid"][:8]
        else:
            # "all" is real information; rendering a broadcast as nothing at
            # all put the useful case in the silent slot.
            target = "all"
        lines.append(
            "[%s] #%d %s (%s) -> %s: %s"
            % (stamp, m["seq"], m["from_name"], m["from_uuid"][:8], target, m["text"])
        )
    return "\n".join(lines)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", default="127.0.0.1", help="bind address (loopback only)")
    p.add_argument("--port", type=int, default=int(os.environ.get("CLAUDE_CHAT_PORT", 8765)))
    args = p.parse_args()

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(
            "refusing to bind %s — this server has no authentication and must "
            "stay on loopback" % args.host,
            file=sys.stderr,
        )
        return 1

    store.init()
    dropped = store.clear_connections()
    if dropped:
        print(
            "cleared %d connection binding(s) from the previous run — those "
            "clients can reclaim their identity by calling chat_join with the "
            "same name" % dropped,
            file=sys.stderr,
        )
    print("claude-chat MCP on http://%s:%d/mcp" % (args.host, args.port), file=sys.stderr)
    print("db: %s" % store.DB_PATH, file=sys.stderr)
    server.run("streamable-http", host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
