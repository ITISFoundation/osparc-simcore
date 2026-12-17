# Chatbot Support Conversation

The support conversation the web-server runs with the Chatbox: which
**Participant** said what, and how that reaches the model. Terms shared with
the rest of the platform live in
[CONTEXT.md](../../../../../../CONTEXT.md).

## Language

**Conversation**:
An ordered list of **Message**s exchanged between **Participant**s.
_Avoid_: Thread, chat history, session

**Participant**:
Whoever or whatever produces a **Message**: a person, a model, an
application.
_Avoid_: Actor, sender, author, user (for this meaning)

**Customer**:
The **Participant** the chatbot is answering — someone using the product,
as opposed to a **Support team member**.
_Avoid_: Client, end user

**Support team member**:
A **Participant** on the product's support staff who writes into the
conversation to help the **Customer**.
_Avoid_: Agent, operator, staff

**Message**:
One entry in a **Conversation**. Carries a **Role** and **Content** and
names the **Participant** that produced it.
_Avoid_: Post, entry

**Role**:
The label on a **Message** that tells the model how to treat it. Not who
spoke — a **Customer** and a **Support team member** carry the same Role —
and not an account's access level.
_Avoid_: Speaker, participant (for this meaning)

**Content**:
What a **Message** says.
_Avoid_: Body, payload

**Turn**:
One **Participant**'s go in the exchange. Can span several **Message**s.
_Avoid_: Round, exchange

**Chatbox**:
The service that answers the **Conversation**, defined in the shared
glossary.
_Avoid_: Chatbot — in this module that word names the web-server
integration, not the service

## Common roles

- `developer`: instructions from the application's developer. Some APIs call
  this `system`, others pass it as a separate parameter.
- `user`: input to the model.
- `assistant`: output from the model. Gemini calls it `model`.
- `tool`: the result of a tool call. Anthropic's API puts it inside a `user`
  message instead.
