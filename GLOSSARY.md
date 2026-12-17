# osparc-simcore

Monorepo of the simcore platform: services, shared packages and tests. This
file is the glossary and nothing else — no implementation details. Sections
group the terms by the area they belong to.

## Language

**Chatbox**:
The external vendor AI service that produces model completions. Callers reach
it through an OpenAI-compatible endpoint.
_Avoid_: Chatbot — that names a caller, not Chatbox

**Chatbot**:
The support-facing software that talks to the **Chatbox** on behalf of a
**Customer**.
_Avoid_: Chatbox — that names the vendor service, not this software

## Chatbot Support Conversation

The support conversation a **Chatbot** runs with the **Chatbox**: which
**Participant** said what, and how that reaches the model.

**Conversation**:
An ordered list of **Message**s exchanged between **Participant**s.
_Avoid_: Thread, chat history, session

**Participant**:
Whoever or whatever produces a **Message**: a person, a model, an
application.
_Avoid_: Actor, sender, author, user (for this meaning)

**Customer**:
The **Participant** the chatbot is answering — someone using the product, as
opposed to a **Support team member**.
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

### Common roles

- `developer`: instructions from the application's developer. Some APIs call
  this `system`, others pass it as a separate parameter.
- `user`: input to the model.
- `assistant`: output from the model. Gemini calls it `model`.
- `tool`: the result of a tool call. Anthropic's API puts it inside a `user`
  message instead.

## Chatbox Usage Limits

The limits the platform puts on **Chatbox** completions: requests per minute,
Spend per window, cumulative Spend per holder, and the organization's total
budget with the vendor.

**Provider Budget**:
The one-time total USD amount the organization may spend with the Chatbox
vendor, across all users. Not periodic.
_Avoid_: T$ (informal), total quota

**Spend**:
The normalized USD cost of one chat completion, derived from token counts
converted at the Blended Rate.
_Avoid_: cost, usage, token usage

**Usage Ledger**:
The record of each chat completion's Spend together with its raw token
counts. Basis for enforcement today and for monitoring and billing later.

**Usage Window**:
The period over which a Window Quota applies, starting at a holder's first
request and running a fixed length. Spend aged out of the window stops
counting against it.
_Avoid_: rolling window, billing period

**Reservation**:
A provisional Spend placed against the Window Quota before a completion
starts, estimated from recent average usage, replaced by the actual Spend
when the completion finishes.
_Avoid_: hold, deposit

**Blended Rate**:
The single platform-wide price per million tokens used to compute Spend from
token counts, in place of per-model prices — the Chatbox answers with a tier
chosen at run time, so the requested model's price is not the paid one.
_Avoid_: price list, per-model price

**Rate Limit**:
The enforcement layer that caps requests per minute. Guards against bursts
and abuse.
_Avoid_: throttle

**Window Quota**:
The enforcement layer that caps Spend within one usage window. Guards
against burning the budget all at once.
_Avoid_: daily limit, soft cap

**Lifetime Cap**:
The enforcement layer that caps the cumulative Spend a holder can ever
consume.
_Avoid_: hard cap (ambiguous with the global one)

**Global Budget Guard**:
The enforcement layer that tracks aggregate Spend against the Provider
Budget, warns before exhaustion and stops completions at a hard-stop
threshold.
_Avoid_: global quota

## Study and Tag

Studies users create and the tags they use to organize and filter them.

**Study tag**:
A tag associated with a study for organizing and filtering studies. Tag details
are visible according to the user's access to that tag.
_Avoid_: project tag

**Default study tag**:
An existing study tag selected as a user preference for automatic application
to studies that user creates.
_Avoid_: default project tag
