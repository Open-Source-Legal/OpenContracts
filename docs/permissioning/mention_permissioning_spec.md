# Mentions and permissions

What people can pick from the `@` menu, and what readers of a message learn about the
things it mentions. How mentions are written, stored and drawn is in
[rich mentions](../architecture/rich_mentions.md).

## What you can pick

There is one GraphQL query for each kind (`config/graphql/search_queries.py`,
`search…ForMention`). The menu offers all kinds but notes. Rows you may not mention are
left out, without a hint that they exist.

| Kind | You can mention it when | Decided in |
| --- | --- | --- |
| Corpus | you created it, hold a grant to create, update or delete, or it is public | `mentions.py::corpuses` |
| Document | you created it or a corpus that holds it, hold such a grant on either, or it is public and either in no corpus or in one you can READ | `mentions.py::documents` |
| Annotation, note | you can READ it | their policies |
| Agent | you can READ it and it is active | `agent_configuration_service.py::search_mentionable_agents` |
| Person | you can see their profile | `user_service.py::get_visible_users` |

- READ alone is not enough for a private corpus or document. A mention draws other people
  to it, so it takes someone who works on it.
- A document that you can READ only through its corpus is offered in the threads and
  chats of that corpus, not elsewhere: outside the corpus the link would not open.
- The server names the corpus that a link leads through (`DocumentType.linkCorpus`). The
  link names the creator of the document too (`?by=`), because others in the corpus can
  have a document with the same slug.
- Superusers follow the same rules. [Ethical walls](ethical_walls.md) apply to all kinds
  but people.
- Visitors get nothing, except that the query for notes gives them public ones.
- With a corpus given, documents, annotations and notes come from that corpus only, and
  agents from that corpus or the whole install.
- People are found by slug and handle. Usernames and email addresses are not searched, so
  the menu cannot confirm that an address has an account.

`mentions.py` is in `opencontractserver/conversations/services/`.

## What readers see

**A mention is part of the message.** Whoever can read the message sees its text and a
link, also when they cannot open what it points to. The menu writes into the message:

| Mention of | Text |
| --- | --- |
| A corpus | its title |
| A document | its title |
| An annotation | the beginning of its content, and its label |

The link holds the slug of the document, or of the corpus that was mentioned. So
mentioning something private in a thread shows that much to every reader of the thread.

Which corpus a document, annotation or agent is in stays out of the message, unless it is
the corpus of the thread (`frontend/src/utils/mentionLink.ts`). For readers who may open
that corpus, `mentionedResources` has the address that leads through it, and a click goes
there. For others the document opens on its own. A document link does not work for readers
who only have READ on the document through its corpus.

**Everything else is decided for each reader.** `mentionedResources` on a message returns
the current title, the corpus of a document, and the content, label and document of an
annotation. `config/graphql/conversation_types.py::resolve_mentions_for_user` leaves out
what the reader cannot READ:

- A document in a link of its own needs READ on the document itself. READ through a
  corpus does not count.
- A document in a link through a corpus needs READ on that corpus, which is enough.
- An annotation needs READ on the annotation, which READ on its corpus gives. Its entry
  names its document.
- Something hidden and something that does not exist look the same: no entry, no error.
- A slug is unique per creator only, so the creator in the link decides which corpus or
  document is meant. In a link through a corpus that is the creator of the corpus, and
  `?by=` names the creator of the document. The entry for a reader has `?by=` only where
  that reader can open another document with the slug, so it is no hint at a hidden one.

Following a link to something you cannot open gives the usual "not found".

## What posting a message does

`opencontractserver/utils/mention_parser.py::link_message_to_resources` stores what the
message names:

- An agent is linked, and answers, only if the author can READ it and it is global or
  belongs to the corpus of the conversation.
- The first document in the text is linked if its address opens it for the author
  (`documents/services/addresses.py::DocumentAddressService.resolve`, which also
  answers the frontend's document routes). Inside a corpus, READ on the corpus is
  enough.
- Annotations named by their database ID are linked if the author can READ them.
  Annotations picked from the menu are named by their GraphQL ID and are not linked.
- A link gives nobody access. Each reader sees only what they can READ.

Someone named as `@username` in plain text is notified if they can read the conversation
(`opencontractserver/notifications/signals.py`). Someone picked from the menu is not
notified.

## Tests

- `opencontractserver/tests/test_mention_permissions.py`: who can mention what
- `opencontractserver/tests/test_mentions.py`: what readers get, and that searches leak
  nothing
- `opencontractserver/tests/permissioning/test_document_addresses.py`: which document an
  address means, and what is linked for its author
- `opencontractserver/tests/test_chat_message_mentioned_resources.py`: who is told the
  corpus of a document or annotation
- `frontend/src/utils/__tests__/mentionLink.test.ts`: what the menu writes
- `frontend/tests/threads/MentionPicking.ct.tsx`: picking a document in a reply, and its link
- `frontend/tests/MentionRendering.ct.tsx`: how mentions are drawn
