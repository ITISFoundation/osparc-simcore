# Glossary Map

Language is kept per bounded context. Each file below is a glossary and
nothing else.

## Contexts

- [Base language](./GLOSSARY.md): terms shared across contexts, such as the
  Chatbox. It also holds the Study and Tag vocabulary: studies users create
  and the tags that organize them.
- [Chatbot Support Conversation](./services/web/server/src/simcore_service_webserver/chatbot/GLOSSARY.md):
  support conversations the web-server runs with the Chatbox
- [Chatbox Usage Limits](./services/api-server/docs/GLOSSARY.md): rate limit,
  window quota, lifetime cap and budget guard on api-server completions

## Relationships

- **Chatbot Support Conversation → Base language**: the service that answers
  those conversations is the Chatbox defined there.
- **Chatbox Usage Limits → Base language**: the same Chatbox. The api-server
  enforces the limits; the web-server reaches the Chatbox without them.
