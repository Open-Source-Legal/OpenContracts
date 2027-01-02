# GraphQL API Reference

## Overview

The collaboration system exposes a comprehensive GraphQL API for creating and managing discussion threads, voting on messages, and moderating content. All mutations include rate limiting and permission checks.

## GraphQL Type Definitions

The types are split by feature. [`config/graphql/schema.graphql`](../../config/graphql/schema.graphql) lists all of them with their fields. Key types:

### Enums

In `config/graphql/enums.py`:

- **ConversationTypeEnum**: `CHAT` (agent-based), `THREAD` (discussion)
- **AgentTypeEnum**: `DOCUMENT_AGENT`, `CORPUS_AGENT`
- **ConversationsChatMessageStateChoices**: `IN_PROGRESS`, `COMPLETED`, `CANCELLED`, `ERROR`, `AWAITING_APPROVAL`
- **ConversationsModerationActionActionTypeChoices**: `LOCK_THREAD`, `UNLOCK_THREAD`, `PIN_THREAD`, `UNPIN_THREAD`, `DELETE_MESSAGE`, `DELETE_THREAD`, `RESTORE_MESSAGE`, `RESTORE_THREAD`

### Object Types

In `config/graphql/conversation_types.py`:

- **ConversationType** — Thread or chat with context FK (`chatWithCorpus` or `chatWithDocument`), moderation fields (`isLocked`, `isPinned` + who/when), messages, and soft-delete timestamp
- **MessageType** — Message with `msgType`, `state`, threading (`parentMessage`/`replies`), denormalized vote counts, and `mentionedAgents`
- **ModerationActionType** — Audit record with `actionType`, `moderator`, and `reason`

Votes, reputation and moderator assignments have no types of their own. The caller's vote is `userVote` on messages and conversations, and reputation is on `UserType` ([below](#user-reputation)). No query lists the moderators of a corpus.

## Queries

**Location**: `config/graphql/conversation_queries.py`

### conversations

**Query conversations by corpus or document**

```graphql
query GetConversations(
  $corpusId: String
  $documentId: String
  $conversationType: ConversationTypeEnum
) {
  conversations(
    corpusId: $corpusId
    documentId: $documentId
    conversationType: $conversationType
  ) {
    edges {
      node {
        id
        title
        description
        conversationType
        isLocked
        isPinned
        creator {
          id
          username
        }
        allMessages {
          id
          content
          upvoteCount
          downvoteCount
        }
      }
    }
  }
}
```

**Implementation**: `config/graphql/conversation_queries.py::q_conversations`, filtered by `config/graphql/filters.py::ConversationFilter`. It returns only the conversations that the caller can read.

### User reputation

**Query user reputation (global or per-corpus)**

```graphql
query GetUserReputation($slug: String!, $corpusId: ID!) {
  userBySlug(slug: $slug) {
    reputationGlobal
    reputationForCorpus(corpusId: $corpusId)
  }
}
```

**Implementation**: `config/graphql/user_types.py::reputation_global` and `reputation_for_corpus`. Both are 0 without a score that the caller may see.

### moderationActions

**Query moderation action audit log**

```graphql
query GetModerationActions(
  $threadId: ID
  $moderatorId: ID
  $actionTypes: [String]
) {
  moderationActions(
    threadId: $threadId
    moderatorId: $moderatorId
    actionTypes: $actionTypes  # "lock_thread", "delete_message", ...
  ) {
    edges {
      node {
        id
        actionType
        moderator {
          username
        }
        reason
        created
      }
    }
  }
}
```

**Implementation**: `config/graphql/conversation_queries.py::q_moderation_actions`

## Mutations

[`config/graphql/schema.graphql`](../../config/graphql/schema.graphql) lists the arguments and payloads of every mutation. Look up how it takes an ID before you declare a variable: most of these take `String!`, but `deleteMessage`, `deleteThread`, `restoreThread` and `rollbackModerationAction` take `ID!`.

### Thread Management Mutations

**Location**: `config/graphql/conversation_mutations.py`

#### createThread

**Create a new discussion thread**

**Rate Limit**: 10 per hour

```graphql
mutation CreateThread(
  $corpusId: String
  $documentId: String
  $title: String!
  $description: String
  $initialMessage: String!
) {
  createThread(
    corpusId: $corpusId
    documentId: $documentId
    title: $title
    description: $description
    initialMessage: $initialMessage
  ) {
    ok
    message
    obj {
      id
      title
      description
      allMessages {
        id
        content
      }
    }
  }
}
```

With `documentId` the thread is about a document, and with both it is about a document in a
corpus. One of them is required.

Creates the thread and its first message together, or neither. The first message goes
through `ConversationService.post_message` like every other one.

**Example**:

```python
# GraphQL variables
{
  "corpusId": "Q29ycHVzVHlwZTox",
  "title": "Best practices for contract review",
  "description": "Let's discuss best practices for reviewing employment contracts",
  "initialMessage": "What are the key clauses to look for in employment contracts?"
}
```

#### createThreadMessage

**Post a new message to a thread**

**Rate Limit**: 30 per minute

```graphql
mutation CreateThreadMessage(
  $conversationId: String!
  $content: String!
) {
  createThreadMessage(
    conversationId: $conversationId
    content: $content
  ) {
    ok
    message
    obj {
      id
      content
      creator {
        username
      }
      created
    }
  }
}
```

**Implementation**: `ConversationService.post_message`
(`opencontractserver/conversations/services/conversation_service.py`). Whoever is signed
in and can read the conversation may post, unless it is locked
([rule](../permissioning/consolidated_permissioning_guide.md)).

**Errors**:
- The conversation is locked
- It does not exist, or the user cannot read it (the same answer)
- The message is blank, or longer than `constants/conversations.py::MAX_MESSAGE_LENGTH`

#### replyToMessage

**Create a nested reply to a message**

**Rate Limit**: 30 per minute

```graphql
mutation ReplyToMessage(
  $parentMessageId: String!
  $content: String!
) {
  replyToMessage(
    parentMessageId: $parentMessageId
    content: $content
  ) {
    ok
    message
    obj {
      id
      content
      parentMessage {
        id
        content
      }
    }
  }
}
```

**Implementation**: `ConversationService.post_message` with `parent_id`. The rule and the
errors are those of `createThreadMessage`.

#### deleteConversation

**Soft delete a conversation**

**Rate Limit**: 30 per minute

**Implementation** (`ConversationService.delete`):
1. Looks the conversation up. It takes READ
2. Checks DELETE on the row OR the moderation power
3. Sets `deleted_at`
4. If a moderator deletes someone else's thread, writes a ModerationAction, which
   notifies the author. Use `deleteThread` to give a reason

**Permissions**:
- Conversation creator can always delete
- Moderators with "delete_threads" permission can delete
- Corpus owners can delete

#### deleteMessage

**Soft delete a message**

**Rate Limit**: 30 per minute

**Implementation** (`ConversationService.delete`): as for `deleteConversation`.
A moderator who deletes someone else's message leaves a ModerationAction.

### Voting Mutations

**Location**: `config/graphql/voting_mutations.py`. Examples: [Voting Workflow](./voting_and_reputation.md#voting-workflow).

#### voteMessage

**Upvote or downvote a message**

**Rate Limit**: 60 per minute

**Implementation**: `opencontractserver/conversations/services/votes.py::DiscussionVoteService.vote_on_message`

- `voteType` is `"upvote"` or `"downvote"`
- Whoever can read a message can vote on it, except for its author
- Voting again with the other type changes the vote. With the same type it changes nothing. Neither is an error
- Signals update the vote counts of the message and the reputation of its author

#### removeVote

**Remove your vote from a message**

**Rate Limit**: 60 per minute

**Implementation**: `opencontractserver/conversations/services/votes.py::DiscussionVoteService.take_back_from_message`. It is no error if there was no vote.

### Moderation Mutations

**Location**: `config/graphql/moderation_mutations.py`. Examples: [Moderation Workflows](./moderation.md#moderation-workflows).

#### Threads

| Mutation | Power that a moderator needs |
|----------|------------------------------|
| `lockThread`, `unlockThread` | `lock_threads` |
| `pinThread`, `unpinThread` | `pin_threads` |
| `deleteThread`, `restoreThread` | `delete_threads` |

- **Implementation**: `ConversationService.moderate`. It checks the [permission](./moderation.md#permission-checking), runs the action and writes the `ModerationAction`, with the optional `reason`
- The payload has the thread in `obj`, or in `conversation` for `deleteThread` and `restoreThread`. It is null for a moderator who cannot read the thread

#### rollbackModerationAction

**Undo a logged action by running its inverse**

**Implementation**: `ConversationService.roll_back`. See [Restoring Deleted Content](./moderation.md#10-restoring-deleted-content).

#### addModerator, updateModeratorPermissions, removeModerator

**Appoint a moderator, change their powers, or dismiss them**

**Implementation**: `opencontractserver/conversations/services/moderators.py::ModeratorService`

- Only for the creator of the corpus
- `permissions` takes the values of `opencontractserver/conversations/models.py::ModeratorPermissionChoices`
- The payloads only have `ok` and `message`

## Rate Limiting

`config/ratelimit/decorators.py::graphql_ratelimit` applies the limits. `config/ratelimit/rates.py::RateLimits` has the categories that other operations share. Most mutations here set a rate of their own.

### Applied Rate Limits

| Mutation | Rate Limit | Reason |
|----------|------------|--------|
| createThread | 10/hour | Prevent thread spam |
| createThreadMessage | 30/minute | Prevent message spam |
| replyToMessage | 30/minute | Prevent reply spam |
| voteMessage | 60/minute | Prevent vote manipulation |
| removeVote | 60/minute | Prevent vote manipulation |
| lockThread | 20/minute | Prevent moderation abuse |
| unlockThread | 20/minute | Prevent moderation abuse |
| pinThread | 20/minute | Prevent moderation abuse |
| unpinThread | 20/minute | Prevent moderation abuse |
| deleteThread | 10/minute | Prevent moderation abuse |
| restoreThread | 10/minute | Prevent moderation abuse |
| rollbackModerationAction | 10/minute | Prevent moderation abuse |
| deleteConversation | 30/minute | Prevent moderation abuse |
| deleteMessage | 30/minute | Prevent moderation abuse |
| addModerator | 20/minute | Prevent permission abuse |
| removeModerator | 20/minute | Prevent permission abuse |
| updateModeratorPermissions | 20/minute | Prevent permission abuse |

All mutations of a user count together, these and others: there is one counter per minute, and one per hour for limits such as that of `createThread`. After ten votes in a minute, for example, `deleteThread` is refused, because its limit is 10. `deleteConversation` and `deleteMessage` use the category `WRITE_LIGHT`, which a deployment can change (`config/settings/ratelimit.py`).

### Rate Limit Errors

The mutation is null, and `errors` has a message such as "Limit exceeded: Max 60 requests per minute. Please try again later."

## Error Handling

### Common Error Responses

```python
# Success response
{
  "ok": true,
  "message": "Thread created successfully",
  "obj": { /* created object */ }
}

# Error response
{
  "ok": false,
  "message": "Conversation not found",
  "obj": null
}
```

### Error Types

The services word the errors: `ConversationService`, `DiscussionVoteService` and `ModeratorService` in `opencontractserver/conversations/services/`. An object that the caller may not see or change gives the same answer as a missing one, such as "Conversation not found" or "Corpus not found".

## Schema Integration

Each module lists its mutations in `MUTATION_FIELDS`, and `config/graphql/schema.py` puts them together:

- Threads and messages: `config/graphql/conversation_mutations.py`
- Votes: `config/graphql/voting_mutations.py`
- Moderation and moderators: `config/graphql/moderation_mutations.py`

## Complete Example Workflow

### 1. Create a Thread

```graphql
mutation {
  createThread(
    corpusId: "Q29ycHVzVHlwZTox"
    title: "Contract Review Best Practices"
    description: "Discussion about reviewing employment contracts"
    initialMessage: "What clauses should we prioritize?"
  ) {
    ok
    message
    obj {
      id
      title
      allMessages {
        id
        content
      }
    }
  }
}
```

### 2. Reply to Initial Message

```graphql
mutation {
  replyToMessage(
    parentMessageId: "Q2hhdE1lc3NhZ2VUeXBlOjEwMA=="
    content: "I always check the non-compete clause first"
  ) {
    ok
    obj {
      id
      content
      parentMessage {
        content
      }
    }
  }
}
```

### 3. Vote on Reply

```graphql
mutation {
  voteMessage(
    messageId: "Q2hhdE1lc3NhZ2VUeXBlOjEwMQ=="
    voteType: "upvote"
  ) {
    ok
    obj {
      id
      upvoteCount
      downvoteCount
    }
  }
}
```

### 4. Pin Important Thread

```graphql
mutation {
  pinThread(
    conversationId: "Q29udmVyc2F0aW9uVHlwZTo1MA=="
    reason: "Important discussion for new users"
  ) {
    ok
    obj {
      id
      isPinned
      pinnedBy {
        username
      }
    }
  }
}
```

### 5. Check User Reputation

```graphql
query {
  userBySlug(slug: "jane-doe") {
    reputationGlobal
    reputationForCorpus(corpusId: "Q29ycHVzVHlwZTox")
  }
}
```

## Frontend Integration

The documents that the frontend sends are in `frontend/src/graphql/mutations.ts` and `frontend/src/graphql/queries.ts`. For a component that uses one, see `frontend/src/components/threads/CreateThreadForm.tsx` with `frontend/src/graphql/mutations.ts::CREATE_THREAD`.

## Agent Mentions

**Location**: `config/graphql/search_queries.py`, `opencontractserver/utils/mention_parser.py`

The agent mentions feature allows users to reference AI agents in chat messages using `@agent:slug` syntax. When a message containing agent mentions is created, the system automatically parses the content and links the mentioned agents to the message.

### Query: search_agents_for_mention

**Search for agents to autocomplete in mention UI**

**Location**: `config/graphql/search_queries.py::q_search_agents_for_mention`

**Rate Limit**: 100/minute (READ_LIGHT)

```graphql
query SearchAgentsForMention(
  $textSearch: String
  $corpusId: ID
) {
  searchAgentsForMention(
    textSearch: $textSearch
    corpusId: $corpusId
  ) {
    edges {
      node {
        id
        name
        slug
        description
        scope
        badgeConfig
      }
    }
  }
}
```

**Implementation**: `opencontractserver/agents/services/agent_configuration_service.py::search_mentionable_agents`

1. Takes the active agents that the caller can read. Anonymous users get none
2. Searches by name, slug, or description using case-insensitive `icontains`
3. With `corpusId`, keeps the global agents and those of that corpus
4. Orders by scope, then by name

**Parameters**:
- `textSearch` (optional): Text to search for in agent name, slug, or description
- `corpusId` (optional): Leaves out the agents of other corpuses

**Example**:

```graphql
# Search for agents matching "document"
query {
  searchAgentsForMention(
    textSearch: "document"
    corpusId: "Q29ycHVzVHlwZTox"
    first: 5
  ) {
    edges {
      node {
        id
        name
        slug
        description
      }
    }
  }
}
```

**Response**:

```json
{
  "data": {
    "searchAgentsForMention": {
      "edges": [
        {
          "node": {
            "id": "QWdlbnRDb25maWd1cmF0aW9uVHlwZTox",
            "name": "Document Assistant",
            "slug": "default-document-agent",
            "description": "AI assistant for analyzing individual documents"
          }
        }
      ]
    }
  }
}
```

### Mention Parsing

**Location**: `opencontractserver/utils/mention_parser.py`

When messages are created via mutations, the system parses Markdown content for mentions:

#### Supported Mention URL Patterns

| Pattern | Resource Type | Example |
|---------|--------------|---------|
| `/users/{userSlug}` | User | `[@john](/users/john-doe)` |
| `/c/{userIdent}/{corpusIdent}` | Corpus | `[@corpus](/c/john/my-corpus)` |
| `/d/{userIdent}/{docIdent}` | Document | `[@doc](/d/john/contract-1)` |
| `/d/{userIdent}/{corpusIdent}/{docIdent}` | Document (in corpus) | `[@doc](/d/john/corpus/doc)` |
| `/d/...?ann={annotationId}` | Annotation | `[@ann](/d/john/doc?ann=123)` |
| `/agents/{agentSlug}` | Agent (global) | `[@agent](/agents/default-document-agent)` |
| `/c/{userIdent}/{corpusIdent}/agents/{agentSlug}` | Agent (corpus-scoped) | `[@agent](/c/john/corpus/agents/my-agent)` |

#### parse_mentions_from_content()

Parses Markdown content and extracts mentioned resource IDs:

```python
from opencontractserver.utils.mention_parser import parse_mentions_from_content

markdown = '''
Check [@Document Assistant](/agents/default-document-agent) for analysis.
See [@contract](/d/john/contract-1) for details.
'''

mentioned = parse_mentions_from_content(markdown)
# Returns:
# {
#     'users': set(),
#     'documents': [DocumentAddress('john', 'contract-1')],
#     'annotations': set(),
#     'corpuses': set(),
#     'agents': {'default-document-agent'}
# }
```

#### link_message_to_resources()

Links parsed mentions to a ChatMessage instance:

```python
from opencontractserver.utils.mention_parser import (
    parse_mentions_from_content,
    link_message_to_resources
)

# Parse mentions from message content
mentioned_ids = parse_mentions_from_content(message.content)

# Link resources to message (with permission checks)
result = link_message_to_resources(chat_message, mentioned_ids)
# Returns:
# {
#     'documents_linked': 1,
#     'annotations_linked': 0,
#     'users_mentioned': 0,
#     'corpuses_mentioned': 0,
#     'agents_linked': 1
# }
```

**Security**: `link_message_to_resources()` looks everything up as the author of the message, and links only what they may read ([rules](../permissioning/mention_permissioning_spec.md#what-posting-a-message-does)).

### Mentioned Agents of a Message

`MessageType.mentionedAgents` is a connection, so the agents are in `edges { node { ... } }`.

### AgentConfigurationType

**Location**: `config/graphql/agent_types.py::AgentConfigurationType`

For mentions: `slug` is the identifier in the link, `mentionFormat` the text to type, `badgeConfig` the icon, color and label to show. `scope` is `GLOBAL` or `CORPUS`, and `corpus` is set for the latter.

### Database Schema

- **ChatMessage.mentioned_agents** — M2M to `AgentConfiguration` (see [`conversations/models.py`](../../opencontractserver/conversations/models.py))
- **AgentConfiguration.slug** — Unique `SlugField` for URL-friendly mentions (see [`agents/models.py`](../../opencontractserver/agents/models.py))

### Default Agents

The system creates default global agents during migration:

| Name | Slug | Description |
|------|------|-------------|
| Document Assistant | `default-document-agent` | AI assistant for analyzing individual documents |
| Corpus Assistant | `default-corpus-agent` | AI assistant for analyzing collections of documents |

### Frontend Integration

`frontend/src/components/threads/MessageComposer.tsx` sets up the TipTap `Mention` extension. Its suggestions come from `frontend/src/components/threads/hooks/useUnifiedMentionSearch.ts`, which sends `frontend/src/graphql/queries.ts::SEARCH_AGENTS_FOR_MENTION`, and `frontend/src/components/threads/UnifiedMentionPicker.tsx` shows them.

The extension renders mentions as Markdown links:
- Input: User types `@doc` and selects "Document Assistant"
- Output: `[@Document Assistant](/agents/default-document-agent)`

### Test Coverage

Agent mention tests are in:
- `opencontractserver/tests/test_agents.py` - Backend tests for search query and mention parsing

## Leaderboard Queries

**Location**: `config/graphql/social_queries.py`

### corpus_leaderboard

**Get top contributors for a corpus by reputation**

```graphql
query GetCorpusLeaderboard($corpusId: ID!, $limit: Int) {
  corpusLeaderboard(corpusId: $corpusId, limit: $limit) {
    id
    username
    reputationForCorpus(corpusId: $corpusId)
  }
}
```

### global_leaderboard

**Get top contributors globally by reputation**

```graphql
query GetGlobalLeaderboard($limit: Int) {
  globalLeaderboard(limit: $limit) {
    id
    username
    reputationGlobal
  }
}
```

### leaderboard (Advanced)

**Get leaderboard with multiple metrics and time scopes**

**Location**: `config/graphql/social_queries.py::q_leaderboard`, returning `config/graphql/social_types.py::LeaderboardType`. See the [example](./LEADERBOARD_IMPLEMENTATION.md).

**Supported Metrics** (LeaderboardMetricEnum):
- `BADGES` - Rank by badge count
- `MESSAGES` - Rank by message count
- `THREADS` - Rank by thread creation count
- `ANNOTATIONS` - Rank by annotation count
- `REPUTATION` - Rank by reputation score

**Supported Scopes** (LeaderboardScopeEnum):
- `ALL_TIME` - All-time statistics (default)
- `MONTHLY` - Last 30 days
- `WEEKLY` - Last 7 days

### community_stats

**Get overall community engagement statistics**

**Location**: `config/graphql/social_queries.py::q_community_stats`, returning `config/graphql/social_types.py::CommunityStatsType`. See the [example](./LEADERBOARD_IMPLEMENTATION.md).

---

*Last Updated: 2026-01-09*
