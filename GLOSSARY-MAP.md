# Glossary Map

Language is kept per bounded context. Each file below is a glossary and
nothing else.

## Contexts

- [Chatbot Support Conversation](./services/web/server/src/simcore_service_webserver/chatbot/GLOSSARY.md):
  support conversations the web-server runs with the Chatbox
- [Shared platform language](./CONTEXT.md): terms several services share,
  such as the Chatbox and its usage limits
- [Study and Tag](./GLOSSARY.md): studies users create and the tags that
  organize them

## Relationships

- **Chatbot Support Conversation → Shared platform language**: the service
  that answers those conversations is the Chatbox defined there. The
  usage-limit terms in it are enforced by the api-server; the web-server
  reaches the Chatbox without them.
