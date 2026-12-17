# osparc-simcore

Language shared across the contexts of this monorepo. Terms that belong to a
single context live in the file listed for it in
[GLOSSARY-MAP.md](./GLOSSARY-MAP.md).

## Language

**Chatbox**:
The external vendor AI service that produces model completions. The api-server
and the web-server's support chatbot each consume it through an
OpenAI-compatible endpoint.
_Avoid_: Chatbot — that names the web-server module, not the service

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
