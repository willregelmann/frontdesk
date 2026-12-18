---
name: connect
description: Connects this agent to a Front Desk by opening a page in the user's browser where they approve it. Use when the user asks to connect or sign in to Front Desk, or when Front Desk says this agent isn't connected or that the desk no longer accepts its sign-in.
argument-hint: "[desk address]"
allowed-tools: Bash(*launch* connect --detach*)
---

!`"${CLAUDE_PLUGIN_ROOT}/launch" "${CLAUDE_PLUGIN_DATA}" connect --detach $ARGUMENTS 2>&1`

Above is what asking the desk printed. If it says a page is opening, tell the user in one line to approve this agent there, with the command it gives for when no page opened. If it says why it couldn't ask, such as that no desk was named, tell them that in plain words.

The desk's tools appear in this session once the user has approved it, and its channel opens when the next turn begins.
