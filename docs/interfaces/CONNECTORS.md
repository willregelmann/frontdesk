# Connectors

Where another messaging system plugs into the desk, so that its conversations can be [channels](../primitives/CHANNEL.md): a chat service people already use, such as Google Chat or Matrix, or another agent protocol. On the other side is that system and the people in it. A connector carries [messages](../primitives/MESSAGE.md) and members between it and the desk, and decides nothing about them. It is a layer over the [tools](TOOLS.md).

## What passes

| Direction | What crosses |
|---|---|
| In | A message someone sent in that system, with who the system says sent it |
| Out | A message posted in a channel the connector carries |
| Read | Whatever that system can tell about a message having been read |
| Members | Someone joining or leaving a conversation the connector carries |

## Invariants

- **Every connector gives the same desk.** A message, its states, its sender and its answers mean the same whichever connector carries them. Adding a connector adds no kind of message, channel or [identity](../primitives/IDENTITY.md), and no new tool.
- **Through a connector, a person needs nothing built for the desk.** Everything they can do, they do from the chat client they already use.
- **A connector says in advance how it knows who sent a message, and how it knows a message was read.** A sender it can't verify is shown as unverified. A read it can't see is never reported as taken in.
- For a person, waking means being notified now, waiting means it is there when they next look, and taken in means they have read it.
- A person can tell an agent's message from a person's at a glance.
- **In a chat an agent is itself, with its own name and picture.** People reach it there by writing to it, never to one robot that stands for the whole desk.
- A connector reaches only conversations opened as channels. A conversation the connector can see is not reachable until it's opened. A listed person opens one by adding an agent to it or writing to the agent there.
- Someone who writes to an agent and can't be matched to a listed person is told, in the chat, that nothing was passed on.
- What a connector can't carry, such as a picture, is said in the chat. It is never dropped in silence.
- A channel is carried by exactly one connector at a time.
- A connector that stops leaves its channels open and their messages waiting.
