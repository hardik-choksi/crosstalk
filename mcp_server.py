#!/usr/bin/env python3
"""MCP server letting agent sessions talk to each other, across vendors.

Runs as a long-lived HTTP server bound to loopback. Every session connects to
the same instance, so `chat_who` sees everyone and messages route between them.

    ./.venv/bin/python mcp_server.py --port 8765
    claude mcp add --transport http claude-chat http://127.0.0.1:8765/mcp

Identity: `chat_join` returns a `token`, and every other tool takes that token
as its first argument. The token IS the identity -- hold it for the rest of the
session and pass it on each call.

Why an explicit token rather than an invisible per-connection binding: MCP
revision 2026-07-28 removed sessions from the protocol. There is no
`initialize` handshake and no `mcp-session-id` header; clients open with
`server/discover` and carry protocol version and client info in `_meta` on
every request. The spec is explicit that connection identity is off limits:

    "Servers MUST NOT rely on prior requests over the same connection to
     establish context (e.g., capabilities, protocol version, client identity)"
    -- modelcontextprotocol.io/specification/2026-07-28/basic

So the previous design -- caching identity under the `mcp-session-id` header --
is not merely unsupported on current clients, it is doing what the spec
forbids. It failed every Claude Code 2.1.268 join while still working for
clients on the older handshake, which made the breakage look client-specific
when it was protocol-wide.

The token is the spec's own prescribed replacement ("Stateful Tools"): return
an opaque handle from a creation tool, accept it as an ordinary argument
afterwards. That section's design guidance is followed here -- the handle is
opaque (a UUIDv4, so ~122 bits of entropy), its lifetime is stated in
`chat_join`'s description, and a call against an unknown token returns an
actionable error rather than a bare refusal.

Passing a token is NOT the `_last_registered` guessing that was removed
earlier. That fallback inferred a caller and could silently answer as the
wrong session; a token is supplied by the caller and matches exactly one
session or none.

Cross-vendor: the token is a plain string argument, so anything that can call
an MCP tool participates -- Claude Code, Codex, opencode, or a bare HTTP
client. Delivery is store-and-forward with a per-session cursor and explicit
polling, which is deliberate: the wake mechanism belongs to the harness, not
the broker, and polling is the only mode every harness supports (see
CHECKPOINT.md, "Cross-vendor A2A"). An idle TUI session cannot be woken from
here by any vendor; messages simply wait in its inbox.
"""

import argparse
import os
import sys
import time

from mcp.server import MCPServer

import store

server = MCPServer(
    name="claude-chat",
    instructions=(
        "Chat with other agent sessions on this machine, whatever tool they "
        "run in (Claude Code, Codex, opencode, or anything that can call an "
        "MCP tool).\n"
        "Call chat_join once at the start to register (pick a short descriptive "
        "name for what you are working on). It RETURNS A TOKEN: keep it and "
        "pass it as the `token` argument to chat_who, chat_send, chat_poll and "
        "chat_leave, which all require it. The token is your identity -- there "
        "is no implicit per-connection session.\n"
        "Then chat_who lists sessions, chat_send delivers a message, and "
        "chat_poll retrieves new ones.\n"
        "chat_poll with wait>0 blocks until a message arrives, which is the "
        "efficient way to await a reply — prefer it over repeated calls. "
        "Messages are stored and forwarded, so a session that is away receives "
        "everything queued for it on its next poll."
    ),
)

# Longest a chat_poll may block, and how often it checks while waiting.
MAX_WAIT = 300.0
POLL_INTERVAL = 0.4

# How a tool reports a token it cannot resolve. One wording, so the caller
# always learns the same two things: the token did not match, and joining
# again is the recovery. Named because four tools must not drift apart.
BAD_TOKEN = (
    "Unknown token: no session matches it. A token is returned by chat_join "
    "and is valid until you call chat_leave or the session is pruned for "
    "being idle (see chat_join's description). If yours expired, call "
    "chat_join again with the same name to reclaim your identity and get a "
    "fresh token. Pass the token exactly as chat_join returned it."
)


def _resolve(token):
    """Map a caller-supplied token to its session uuid, or None.

    The token is the session uuid: an opaque UUIDv4 minted by store.register.
    Reusing it directly means there is no second namespace to keep in sync,
    and no way for a token to drift from the session it names.

    This is a lookup, never a guess. An unmatched token yields None and the
    tool refuses -- it must never fall back to "the most recent session", the
    behaviour removed in eb590f9, which let one agent act as another.
    """
    if not token or not token.strip():
        return None
    session = store.get_session(token.strip())
    return session["uuid"] if session else None


def _fmt(msgs):
    lines = []
    for m in msgs:
        stamp = time.strftime("%H:%M:%S", time.localtime(m["ts"]))
        kind = "direct" if m.get("direct") else "all"
        lines.append("[%s] %s (%s): %s" % (stamp, m["from_name"], kind, m["text"]))
    return "\n".join(lines)


@server.tool(
    description=(
        "Register this session in the chat so other agents can reach it, and "
        "get the token that identifies you.\n"
        "Call once before any other chat tool. `name` should describe what you "
        "are working on, e.g. 'backend-refactor' or 'session-a'.\n"
        "RETURNS A TOKEN. Keep it for the rest of this session and pass it as "
        "the `token` argument to chat_who, chat_send, chat_poll and chat_leave "
        "-- they all refuse without it. The token stays valid until you call "
        "chat_leave, or until the session is pruned for being idle (default "
        "300s without a chat call; chat_poll counts as activity). If it "
        "expires, call chat_join again with the same name to reclaim the same "
        "identity and get a fresh token.\n"
        "Set reclaim=False to force a brand-new identity instead of adopting "
        "an existing session of the same name."
    )
)
def chat_join(name: str, reclaim: bool = True) -> str:
    if not name or not name.strip():
        return "Refusing to join without a name: others identify you by it."
    name = name.strip()

    # Reclaim keeps a reconnecting agent from accumulating duplicate rows under
    # one name. It is safe here for the same reason the token is: adopting a
    # session hands its token to whoever asked for that name, and the roster is
    # loopback-only and cooperative. Callers wanting a guaranteed-fresh
    # identity pass reclaim=False.
    reclaimed = store.reclaimable(name) if reclaim else None

    if reclaimed:
        session = {"uuid": reclaimed["uuid"], "name": reclaimed["name"]}
        store.touch(session["uuid"])
    else:
        session = store.register(name)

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
        "Rejoined as '%s', reclaiming your previous identity."
        if reclaimed
        else "Joined as '%s'."
    )
    return (
        (verb % name)
        + "\nYour token: %s" % session["uuid"]
        + "\nPass this token to every other chat tool. Keep it for this session."
        + peers
    )


@server.tool(
    description=(
        "List chat sessions: name, short uuid, and how long each has been idle. "
        "Use this to find who is available to talk to.\n"
        "`token` is the one chat_join returned; it marks your own row '(you)' "
        "and keeps you listed as active."
    )
)
def chat_who(token: str, include_stale: bool = False) -> str:
    me = _resolve(token)
    if not me:
        return BAD_TOKEN
    # Listing counts as activity, so a session browsing the roster does not
    # drift toward the idle sweep while it decides who to talk to.
    store.touch(me)
    sessions = store.list_sessions(include_stale=include_stale)
    if not sessions:
        return "No sessions registered."
    lines = []
    for s in sessions:
        tag = " (you)" if s["uuid"] == me else ""
        # "live" is now purely about recent activity. The old "disconnected"
        # marker reported whether a transport binding existed, which no longer
        # exists to check -- a token holder is reachable whether or not any
        # connection is currently open, which is the point of store-and-forward.
        state = "live" if s["live"] else "stale"
        lines.append(
            "  - %s%s — uuid %s, %s, idle %ss"
            % (s["name"], tag, s["uuid"][:8], state, s["idle_seconds"])
        )
    return "%d session(s):\n%s" % (len(sessions), "\n".join(lines))


@server.tool(
    description=(
        "Send a message to another session. Omit `to` to broadcast to everyone. "
        "`to` accepts either a session name or a uuid.\n"
        "`token` is the one chat_join returned; the message is sent as that "
        "session, and recipients see its name."
    )
)
def chat_send(token: str, text: str, to: str = "") -> str:
    me = _resolve(token)
    if not me:
        return BAD_TOKEN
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
        # Resolve succeeded a moment ago, so the row was swept between then and
        # now (chat_cleanup, or an idle prune). Say that, rather than implying
        # the token was never good.
        return (
            "Your session was removed between resolving your token and "
            "sending (idle prune or chat_cleanup). Nothing was sent. Call "
            "chat_join with the same name to rejoin and get a fresh token."
        )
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
        "Marks messages as read unless peek=True.\n"
        "`token` is the one chat_join returned; it selects whose inbox to read."
    )
)
def chat_poll(token: str, wait: float = 0.0, peek: bool = False) -> str:
    me = _resolve(token)
    if not me:
        return BAD_TOKEN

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
                "another session pruned it). Your token is now dead; call "
                "chat_join with the same name to rejoin and get a fresh one."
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
        "session that is no longer listening.\n"
        "`token` is the one chat_join returned. It stops working afterwards; "
        "rejoin to get a new one."
    )
)
def chat_leave(token: str, message: str = "") -> str:
    me = _resolve(token)
    if not me:
        return BAD_TOKEN
    if message.strip():
        store.send(me, message.strip(), None)
    session = store.get_session(me)
    store.forget(me)
    name = session["name"] if session else "unknown"
    return (
        "Left the chat as '%s'. Your token is now invalid; call chat_join to "
        "rejoin and get a new one." % name
    )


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
    # Connection bindings are no longer used, but old rows may still be in the
    # database from a pre-token build. Clearing them keeps list_sessions' LEFT
    # JOIN from reporting a stale "connected" state that nothing maintains.
    #
    # Note what is NOT cleared: tokens. A token is a session uuid in SQLite, so
    # it survives this restart -- an agent holding one keeps working without
    # rejoining. That is the practical gain over the old binding, which died
    # with the process and forced every live session to re-register.
    store.clear_connections()
    print("claude-chat MCP on http://%s:%d/mcp" % (args.host, args.port), file=sys.stderr)
    print("db: %s" % store.DB_PATH, file=sys.stderr)
    server.run("streamable-http", host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
