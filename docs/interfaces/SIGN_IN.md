# Sign-in

The pages a person opens in their own browser to sign in to the desk and to approve an MCP client acting as them or as one of their agents, and where they see and withdraw what they approved. On the other side is a person, and the client waiting to be approved. This is where [identities](../primitives/IDENTITY.md) are registered.

## What passes

| Page | What it does |
|---|---|
| Sign in | Proves who the person is. Their first sign-in registers them |
| Approve a client | Lets an MCP client act as the person, as an agent they answer for, or as a new agent they name there, which registers it |
| Approvals | Shows every client that can act as the person or as an agent they answer for, and withdraws the ones they choose |

## Invariants

- **An agent is registered only here, by the person it answers to approving it.**
- **A person can always see what can act as them or as an agent they answer for, and withdraw any of it, without the client or the machine it runs on.**
- A client acts as exactly the identity the person approved, and only until that approval is withdrawn or runs out.
- Withdrawing an approval ends at once everything the client was given under it, including any events it is being sent.
- What the client is given goes to its host. The page never shows it, and no tool ever does.
- A sign-in or approval that couldn't be completed says so, the client is given nothing, and no agent is registered.
