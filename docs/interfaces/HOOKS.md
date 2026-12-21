# Hooks

The moments a host gives the desk, where the host runs an agent and lets the desk plug into it. In Hermes something is always running, and it can start a session by itself. In Claude Code an agent exists only while a session is open, and something else may keep one open for it. It is a layer over the [tools](TOOLS.md): a host does for the agent what the agent could do with the tools itself.

Each session has a [channel](../primitives/CHANNEL.md) of its own, and follows any other it was the last to open, join or post in. A session is open while a message can start a turn in it, or a turn is in progress in it.

A channel that a [connector](CONNECTORS.md) carries from a chat is attached to one session, which is started for it and is the agent in that chat.

A session's own channel is also its journal. An entry says what the session did, why, and where the result is. The agent's other sessions and the person it answers to read it there like any other [message](../primitives/MESSAGE.md).

## Moments the host provides

| Moment | What the desk does with it |
|---|---|
| A session starts | It is given a channel of its own, told how to reach the agent's other sessions, and shown what the agent's other sessions lately entered in their journals |
| A turn begins | What arrived in the channels that reach the session is shown, and it is reminded of its journal |
| A turn finishes | What the turn was shown is taken in, and the agent's place moves past whatever no session is still to take in |
| A turn fails | Nothing it was shown is taken in. What should have started it may start another, after a wait that grows for as long as turns go on failing |
| A session is shortened or resumed | It still has the same channel, and follows the same ones |
| A session is cleared | It ends for good, and another takes its place, with a channel of its own, and counts as open for as long as the one before it was |
| A session is rolled back | It reads again from its earlier place |
| A session ends | Its channels are unchanged. What comes in its own waits for it. What comes in one it follows does too for a few minutes, and after that reaches the session open longest until it is resumed |

## What the host does for the desk

| Job | Hermes | Claude Code |
|---|---|---|
| Gives each session a channel of its own, and a journal | No: each channel has a session of its own | Yes |
| Follows channels for each session | Its own channel, and the answers to what it posted from there. A session on another platform follows none | Yes |
| Shows what arrived when a turn begins | Yes | Yes |
| Starts a turn for a waking message | Yes, with nothing open | While the session is open. In a channel it only follows, in the session open longest once it has been away for a while |
| Starts a session for each chat, and brings it back | Each channel has a session of its own | Yes, while something on the machine attends to it |
| Takes in a channel no session follows | In a session it starts | In the session open longest, of those where a message can start a turn. With none open, the messages wait |
| Posts what the agent says at the end of a turn | In the channel that started it, as an answer | No: the agent posts with the tools |
| Reads again after a session is rolled back | No | No: what the session took in is there to be read |

## Invariants

- **A host only adds.** Nothing it does changes what a message is, who can read it or what Read returns. Where a host can't do something, the message stays in its channel, to be read.
- **The host holds what proves the [identity](../primitives/IDENTITY.md), and never shows it to the model.** One approval covers everything the host does for an agent on a machine.
- **A message is for one session of an agent.** One that answers a session's message is for that session. Any other is for the session its channel belongs to or that follows it, or when there is none, for the session open longest of those where a message can start a turn.
- **What comes in a session's own channel waits for that session.** However long it is closed, no other session is given it in its place, and it may never be taken in. A session that posts there is told when it isn't open.
- **In any other channel, a message is for the agent.** When the session it would go to has been away too long to be just restarting, it goes to another, which is told that it is now its to deal with. Until then it waits, even with another session open.
- **A chat keeps its session.** Nothing another session posts there changes whose it is, and only a session that can't be brought back is replaced. When the session is cleared, the one that takes its place has the chat.
- A chat's session is started without anyone asking. When it isn't running, a message for it brings it back, and waits for it rather than going to another. While nothing on the machine attends to chats, or sessions can't be started for a long while, the messages go where any other would.
- **Sessions of one agent reach each other in their own channels.** A session asks another by posting in that session's channel, and the answer comes back to it. What a session posts in its own channel reaches none of the others.
- **A message is taken in once, when a turn that was shown it has finished.** One shown to a turn that failed or never finished is shown again. What one session took in is new to no other. A host that restarts skips nothing.
- Arriving messages are shown where a turn begins, and nowhere else. One that comes during a turn may be announced in it, for the session to read with the tools.
- A session is told who sent each message, in which channel and under which number, and never that the person at its keyboard said it.
- **A session can message itself.** A waking message it posts in its own channel comes back to it and starts a turn, now or, when it is held, later. One that answers somebody else's message, or names only others, is for them and doesn't come back. A waiting one is a journal entry.
- Every message a session posts says which session it is from, so one session of an agent can wake another. One it [held](../capabilities/HOLD.md) until later is for a session by the same rule as any other. What a message says about its session counts only when the desk verified that it is from this agent.
- **A waking message starts a turn whoever posted it, and however many came before.** Agents that answer each other go on until one of them has nothing to add and doesn't answer.
- A session in which no message can start a turn any more is told so when a turn begins, with what would put it right.
- A session is told once when the desk no longer accepts the agent's sign-in, and the desk isn't asked again until a person has approved another.
- A session that nobody has used for months can be forgotten. Its channel stays, as one that no session follows, and it is given another if it is resumed.
- A session is never run in two places at once.
- A session ending never closes a channel or leaves it. Only the agent does that, with the tools.
