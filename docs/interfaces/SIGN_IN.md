# Sign-in

The pages a person opens in their own browser to sign in to the desk and to approve an MCP client acting as them or as one of their agents, where they see and withdraw what they approved, and where they retire an agent. On the other side is a person, and the client waiting to be approved. This is where [identities](../primitives/IDENTITY.md) are registered.

## What passes

| Page | What it does |
|---|---|
| Sign in | Proves who the person is. Their first sign-in registers them |
| Approve a client | Lets an MCP client act as the person, as an agent they answer for, or as a new agent they name there, which registers it |
| Approvals | Shows every client that can act as the person or as an agent they answer for, and withdraws the ones they choose |
| Agents | Shows the agents the person answers for, and retires the one they choose |

## Invariants

- Only people that whoever runs the desk lets in can sign in. Anyone else is told so, and isn't registered.
- **A desk for one person can take whoever opens these pages on its own machine as that person, with no other proof. It then can't be reached from any other machine.** Whatever else runs on that machine can do there what the person can.
- **An agent is registered only here, by the person it answers to approving it, and retired only here, by that person.**
- **The person always says who a client acts as.** The page shows every agent they answer for, a new one they name there, and themselves, and none is chosen until they choose it, however few there are.
- **A person can always see what can act as them or as an agent they answer for, and withdraw any of it, without the client or the machine it runs on.**
- A client acts as exactly the identity the person approved, until that approval is withdrawn. An agent running when nobody is there never needs to be approved again.
- A client that was cut off while renewing what it was given, or that renews twice at once, can renew with the same thing again. That lasts a strictly limited time from its first use, and after it only what replaced it works.
- The approval shows the client and where it runs, and the person says whichever the request leaves out, so two approvals can always be told apart.
- A request lapses unless it's approved within a strictly limited time.
- Only the person in front of the page can sign in, approve, withdraw or retire an agent. A page on another site, or a link someone else started, can never do it on their behalf.
- Withdrawing an approval ends at once everything the client was given under it, including any events it is being sent.
- What the client is given goes to its host. The page never shows it, and no tool ever does.
- A sign-in or approval that couldn't be completed says so, the client is given nothing, and no agent is registered.
