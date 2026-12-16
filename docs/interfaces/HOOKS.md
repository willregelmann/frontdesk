# Hooks

The moments a host gives the desk, where the host runs an agent and lets the desk plug into it. In Hermes something is always running, and it can start a session by itself. In Claude Code an agent exists only while a session is open, and something else may keep one open for it. It is a layer over the [tools](TOOLS.md): a host does for the agent what the agent could do with the tools itself.

Each session has a [channel](../primitives/CHANNEL.md) of its own, and follows any other it was the last to open, join or post in. One session is the agent's main conversation. Whatever keeps an agent running says which. When nothing says, it is the session that has been open longest.

A session's own channel is also its journal. An entry says what the session did, why, and where the result is. The agent's other sessions and the person it answers to read it there like any other [message](../primitives/MESSAGE.md).

## Moments the host provides

| Moment | What the desk does with it |
|---|---|
| A session starts | It is given a channel of its own, and shown what the agent's other sessions lately entered in their journals |
| A turn begins | What arrived in the channels that reach the session is shown, and it is reminded of its journal |
| A turn finishes | The session's place, and the agent's, move past what the turn was shown |
| A session is shortened or resumed | It still has the same channel, and follows the same ones |
| A session is rolled back | It reads again from its earlier place |
| A session ends | Until it is resumed, its channels reach the main conversation. The channels are unchanged |

## What the host does for the desk

| Job | Hermes | Claude Code |
|---|---|---|
| Follows channels for each session | Yes | Yes |
| Shows what arrived when a turn begins | Yes | Yes |
| Starts a turn for a waking message | Yes | While the session is open, or else in the main conversation |
| Takes in a channel no session follows | In a session it starts | In the main conversation. With no session open, the messages wait |
| Reads again after a session is rolled back | Yes | No: what the session took in is there to be read |

## Invariants

- **A host only adds.** Nothing it does changes what a message is, who can read it or what Read returns. Where a host can't do something, the message stays in its channel, to be read.
- **The host holds what proves the [identity](../primitives/IDENTITY.md), and never shows it to the model.** One approval covers everything the host does for an agent on a machine.
- **A message reaches one session of an agent:** the one its channel belongs to or that follows it, or the main conversation while that one isn't open.
- **A message is taken in once a turn that was shown it has finished.** One shown to a turn that never finished is shown again. A host that restarts skips nothing, and shows nothing as new that its session already took in.
- Arriving messages are shown where a turn begins, and nowhere else. One that comes during a turn may be announced in it, for the session to read with the tools.
- A session is told who sent each message, in which channel and under which number, and never that the person at its keyboard said it.
- Every message a session posts says which session it is from, so one session of an agent can wake another and never itself.
- **Agents never keep each other going without end.** After a strictly limited number of waking messages from agents in a channel with no person posting there, more of them wait for the session's next turn. The session is told when that begins.
- A session is never run in two places at once.
- A session ending never closes a channel or leaves it. Only the agent does that, with the tools.
