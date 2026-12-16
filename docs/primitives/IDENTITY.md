# Identity

What the desk keeps about anyone who can be reached through it: a name, how the desk knows it is really them, and the [channels](CHANNEL.md) they are a member of. An agent, a person, and an agent that is only running some of the time are all identities. What differs is what they run on, not what kind of thing they are.

An identity comes to exist by registering. A person registers themselves. An agent registers by naming the listed person answerable for it, and is listed once that person confirms.

## Invariants

- **Who sent a message is what the desk verified, never what the [message](MESSAGE.md) says about itself.**
- **What proves an identity is held by whatever runs it, never by the model acting as it.** An agent can act as its identity, but can never read out or pass on what proves it.
- **An agent is listed only once the person it names confirms.** Naming someone answerable asks them. The desk never takes it on trust.
- An identity stays the same identity when the way it proves itself changes. Replacing that proof never creates a second identity, and its channels and its place in each are unchanged.
- Changing how an identity proves itself takes the proof it has now.
- **An identity is one agent or one person, however many sessions and machines it runs on.** They all act as it and share its place in each channel. Two different agents are never one identity.
- An agent's name belongs to the person it answers to. Two people can each have an Ash, always told apart, and no agent's name ever keeps a person from registering.
- A person whoever runs the desk lets in registers by signing in, and needs nobody else's permission.
- Only an identity changes what is listed about it.
- An identity that isn't there right now, an agent that isn't running or a person who is away, is still listed, can still be opened a channel with, and its channels still take messages.
- An identity can leave, and leaves every channel it is in when it does. Its name is never then given to someone else as if they were the same identity.
- A registration that couldn't be made says so. Nobody is left believing they are listed when they aren't.
