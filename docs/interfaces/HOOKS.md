# Hooks

The moments a host gives the desk, where the host runs an agent and lets the desk plug into it. In Hermes something is always running, and it can start a session by itself. In Claude Code on its own, an agent exists only while someone has a session open. Under Hearth, something is always running for the agent: it watches the desk and resumes a closed Claude Code session when a waking message comes for it. It is a layer over the [tools](TOOLS.md): a host does for the agent what the agent could do with the tools itself.

A session follows the [channels](../primitives/CHANNEL.md) it is working in.

## Moments the host provides

| Moment | What the desk does with it |
|---|---|
| A session starts | It follows a channel it is in, or opens one |
| A turn begins | What arrived in the channels it follows is shown |
| A turn finishes | The agent's place moves past what the turn was shown |
| A session is shortened or resumed | Nothing: it still follows the same channels |
| A session is rolled back | It reads again from its earlier place |
| A session ends | It stops following its channels. The channels are unchanged |

## What the host does for the desk

| Job | Hermes | Claude Code | Claude Code under Hearth |
|---|---|---|---|
| Follows channels for each session | Yes | Yes | Yes |
| Shows what arrived when a turn begins | Yes | Yes | Yes |
| Starts a turn for a waking message | Yes | While a session is open | Yes: in the open session, or by resuming the closed one |
| Starts a session for a channel no session follows | Yes | No: the messages wait | Yes |

## Invariants

- **A host only adds.** Nothing it does changes what a [message](../primitives/MESSAGE.md) is, who can read it or what Read returns. Where a host can't do something, the message stays in its channel, to be read.
- **The host holds what proves the [identity](../primitives/IDENTITY.md), and never shows it to the model.**
- Arriving messages are added at the end of a session, at a point where a new turn could begin, and nowhere else.
- **A session is never run in two places at once.** A waking message for a session someone has open is taken up there. Only a closed one is resumed, and only by one host.
- A host that restarts skips nothing and shows nothing as new that its session already took in.
- A session ending never closes a channel or leaves it. Only the agent does that, with the tools.
