# Moderation System

## Overview

The moderation system provides corpus owners and designated moderators with tools to manage discussions, maintain community standards, and handle inappropriate content. The system features granular permissions, complete audit trails, and reversible moderation actions.

## Core Concepts

### Permission Hierarchy

1. **Superusers**: Full access to all moderation features
2. **Corpus Owners**: Complete moderation control over their corpus
3. **Designated Moderators**: Specific permissions granted by corpus owners
4. **Content Creators**: Can delete their own messages

### Moderation Actions

- **Lock Thread**: Prevent new messages in a conversation
- **Unlock Thread**: Re-enable posting to a locked conversation
- **Pin Thread**: Highlight important discussions at the top
- **Unpin Thread**: Remove thread from pinned position
- **Delete Message**: Soft delete individual message
- **Delete Thread**: Soft delete entire conversation
- **Restore**: Restore soft-deleted content

### Granular Permissions

Moderators can be granted specific permissions:

- `lock_threads`: Lock/unlock conversations
- `pin_threads`: Pin/unpin conversations
- `delete_messages`: Delete individual messages
- `delete_threads`: Delete entire conversations

## Database Models

### CorpusModerator

**Purpose**: Designates users as moderators with specific permissions.

**Location**: `opencontractserver/conversations/models.py::CorpusModerator`

There is one row for each user and corpus. `permissions` is a list of values of `opencontractserver/conversations/models.py::ModeratorPermissionChoices`, the [granular permissions](#granular-permissions) above, and `assigned_by` is who appointed them last.

### ModerationAction

**Purpose**: Immutable audit log of all moderation actions.

**Location**: `opencontractserver/conversations/models.py::ModerationAction`, with the actions in `opencontractserver/conversations/models.py::ModerationActionType`

- `conversation` is the thread. `message` is only set for an action on a message
- `moderator`, `reason` and `created_at` say who did it, why and when
- `opencontractserver/conversations/models.py::record_moderation` changes the row and writes the entry in one transaction. Nothing edits an entry after that

### Conversation Moderation Fields

**Location**: `opencontractserver/conversations/models.py::Conversation`

- Locking: `is_locked`, `locked_by`, `locked_at`
- Pinning: `is_pinned`, `pinned_by`, `pinned_at`
- Soft deletion: `deleted_at`, on messages too. Who deleted it is in the `ModerationAction`, unless authors deleted their own

## Moderation Workflows

### 1. Designating Moderators

**GraphQL Mutation**:

```graphql
mutation {
  addModerator(
    corpusId: "Q29ycHVzVHlwZTox"
    userId: "VXNlclR5cGU6NQ=="
    permissions: ["lock_threads", "pin_threads", "delete_messages"]
  ) {
    ok
    message
  }
}
```

**Implementation**: `opencontractserver/conversations/services/moderators.py::ModeratorService.appoint`

- Only the creator of the corpus appoints moderators. Everybody else gets "Corpus not found"
- The new moderator has to be someone whose profile the creator can see
- Someone who moderates the corpus already gets these permissions in place of the old ones

### 2. Updating Moderator Permissions

**GraphQL Mutation**:

```graphql
mutation {
  updateModeratorPermissions(
    corpusId: "Q29ycHVzVHlwZTox"
    userId: "VXNlclR5cGU6NQ=="
    permissions: ["lock_threads", "delete_threads"]  # Replaces the old list
  ) {
    ok
    message
  }
}
```

**Implementation**: `opencontractserver/conversations/services/moderators.py::ModeratorService.change_permissions`. Unlike `addModerator`, it fails for someone who is no moderator yet.

### 3. Removing Moderators

**GraphQL Mutation**:

```graphql
mutation {
  removeModerator(
    corpusId: "Q29ycHVzVHlwZTox"
    userId: "VXNlclR5cGU6NQ=="
  ) {
    ok
    message
  }
}
```

**Implementation**: `opencontractserver/conversations/services/moderators.py::ModeratorService.dismiss`. It is no error if they were no moderator.

The thread and message actions below are methods on `Conversation` and
`ChatMessage` in `opencontractserver/conversations/models.py`. Each one checks
the moderator, changes the row and writes the `ModerationAction`. The thread
mutations in `config/graphql/moderation_mutations.py` reach them through
`ConversationService.moderate`.

### 4. Locking Threads

**Use Case**: Prevent further discussion on resolved or inappropriate threads.

**GraphQL Mutation**:

```graphql
mutation {
  lockThread(
    conversationId: "Q29udmVyc2F0aW9uVHlwZTo1MA=="
    reason: "Discussion has become unproductive"
  ) {
    ok
    message
    obj {
      isLocked
      lockedBy {
        username
      }
      lockedAt
    }
  }
}
```

**Effect**:
- `is_locked` set to `True`
- New messages and edits are refused, also from agents and open chat sockets
  (`shared/services/authorization/discussions.py::postable`)
- Existing messages remain visible
- Can be unlocked later

### 5. Unlocking Threads

**GraphQL Mutation**:

```graphql
mutation {
  unlockThread(
    conversationId: "Q29udmVyc2F0aW9uVHlwZTo1MA=="
    reason: "Issue resolved, reopening discussion"
  ) {
    ok
    obj {
      isLocked
    }
  }
}
```

### 6. Pinning Threads

**Use Case**: Highlight important announcements or FAQs.

**GraphQL Mutation**:

```graphql
mutation {
  pinThread(
    conversationId: "Q29udmVyc2F0aW9uVHlwZTo1MA=="
    reason: "Important community guidelines"
  ) {
    ok
    obj {
      isPinned
      pinnedBy {
        username
      }
      pinnedAt
    }
  }
}
```

**Effect**:
- Thread appears at top of list (frontend sorting)
- Highlighted visually (frontend styling)
- Multiple threads can be pinned

### 7. Unpinning Threads

**GraphQL Mutation**:

```graphql
mutation {
  unpinThread(
    conversationId: "Q29udmVyc2F0aW9uVHlwZTo1MA=="
  ) {
    ok
    obj {
      isPinned
    }
  }
}
```

### 8. Deleting Messages

**Use Case**: Remove spam, harassment, or off-topic content.

**GraphQL Mutation**:

```graphql
mutation {
  deleteMessage(
    messageId: "Q2hhdE1lc3NhZ2VUeXBlOjEwMA=="
  ) {
    ok
    message
  }
}
```

**Effect**:
- Message marked as deleted (`deleted_at` timestamp set)
- Hidden from default queries (via `SoftDeleteManager`)
- Can be restored later
- Writes a `ModerationAction` and notifies the author, unless authors delete
  their own message

### 9. Deleting Threads

**Use Case**: Remove entire inappropriate discussions.

**GraphQL Mutation**:

```graphql
mutation {
  deleteThread(
    conversationId: "Q29udmVyc2F0aW9uVHlwZTo1MA=="
    reason: "Spam"
  ) {
    ok
    message
  }
}
```

**Permissions**:
- Conversation creator can always delete
- Moderators must have "delete_threads" permission
- Corpus owners can delete any thread in their corpus

**Effect**:
- Conversation and all messages hidden
- Data preserved for audit trail
- Can be restored
- `deleteConversation` does the same without a reason. It writes no
  `ModerationAction` when creators delete their own thread

### 10. Restoring Deleted Content

- `restoreThread` brings back a thread. It takes the same power as deleting one.
- `rollbackModerationAction` undoes a logged deletion of a thread or a message, if
  nothing has undone or repeated it since.
- Whoever started a thread moderates it, but cannot bring back a message of their own
  that someone else removed.
- A message that its author deleted has no log entry to roll back, and no
  mutation restores it. `ChatMessage.restore_message` does.

## Permission Checking

`opencontractserver/shared/services/authorization/discussions.py::can_moderate`
decides who may run which action. `Conversation.can_moderate(user, action)`
calls it.

- Superusers and the creator of a conversation can always moderate it.
- Owners of the corpus or document that a **thread** belongs to can moderate
  the thread.
- A `CorpusModerator` needs the power that matches the action. For example,
  `lock_threads` covers locking and unlocking.
- A chat is personal. Owning the corpus or document it is about gives no say
  over it.

A moderator who cannot read a thread can still act on it when it is reported to
them, but the mutation then returns no thread.

## Audit Trail

Every moderation action writes a [ModerationAction](#moderationaction).

### Querying Audit Log

**By Conversation**:

```python
actions = ModerationAction.objects.filter(
    conversation=conversation
).order_by("-created_at")

for action in actions:
    print(f"{action.moderator.username} {action.action_type} at {action.created_at}")
    if action.reason:
        print(f"  Reason: {action.reason}")
```

**By Moderator**:

```python
actions = ModerationAction.objects.filter(
    moderator=user
).order_by("-created_at")
```

**By Action Type**:

```python
deletions = ModerationAction.objects.filter(
    action_type=ModerationActionType.DELETE_MESSAGE
)
```

**GraphQL**: `moderationActions` filters by thread, corpus, moderator and action type, see the [example](./graphql_api.md#moderationactions). Owners and moderators of a corpus get the actions on its threads, and superusers get all. `frontend/src/components/moderation/ModerationDashboard.tsx` shows them.

### Use Cases for Audit Trail

1. **Transparency**: Users can see moderation history
2. **Accountability**: Track moderator actions
3. **Appeals**: Review moderation decisions
4. **Analytics**: Identify patterns (e.g., which threads require most moderation)
5. **Compliance**: Legal/regulatory requirements

## Rate Limiting

Each mutation has its own limit, but they share one counter, see [Applied Rate Limits](./graphql_api.md#applied-rate-limits). The limits prevent abuse, and leave room for legitimate batches of actions.

## Frontend Integration (Planned)

### Moderator UI Components

**Moderator Badge**:

```typescript
function ModeratorBadge({ user, corpus }) {
  const { data } = useQuery(GET_MODERATOR_STATUS, {
    variables: { userId: user.id, corpusId: corpus.id }
  });

  if (!data?.isModerator) return null;

  return <Badge>Moderator</Badge>;
}
```

**Moderation Controls**:

```typescript
function ThreadModerationControls({ conversation }) {
  const [lockThread] = useMutation(LOCK_THREAD);
  const [pinThread] = useMutation(PIN_THREAD);
  const [deleteThread] = useMutation(DELETE_THREAD);

  // Check user permissions
  const canModerate = conversation.canModerate;
  const permissions = conversation.moderatorPermissions;

  if (!canModerate) return null;

  return (
    <div>
      {permissions.includes("lock_threads") && (
        <Button onClick={() => lockThread({ variables: { conversationId: conversation.id } })}>
          {conversation.isLocked ? "Unlock" : "Lock"}
        </Button>
      )}
      {permissions.includes("pin_threads") && (
        <Button onClick={() => pinThread({ variables: { conversationId: conversation.id } })}>
          {conversation.isPinned ? "Unpin" : "Pin"}
        </Button>
      )}
      {permissions.includes("delete_threads") && (
        <Button onClick={() => deleteThread({ variables: { conversationId: conversation.id } })}>
          Delete
        </Button>
      )}
    </div>
  );
}
```

**Moderator Management**:

```typescript
function ModeratorManagement({ corpus }) {
  const [addModerator] = useMutation(ADD_MODERATOR);
  const [removeModerator] = useMutation(REMOVE_MODERATOR);

  // Only corpus owners see this
  if (!corpus.isOwner) return null;

  return (
    <div>
      <h3>Moderators</h3>
      {corpus.moderators.map(mod => (
        <div key={mod.id}>
          {mod.user.username}
          <PermissionList permissions={mod.permissions} />
          <Button onClick={() => removeModerator({ variables: { userId: mod.user.id } })}>
            Remove
          </Button>
        </div>
      ))}
      <AddModeratorForm onAdd={addModerator} />
    </div>
  );
}
```

## Best Practices

### 1. Provide Reasons

Always include a `reason` when moderating. The mutations on threads and `rollbackModerationAction` take one. `deleteMessage` and `deleteConversation` don't.

**Benefits**:
- Transparency for users
- Context for appeals
- Learning for community

### 2. Graduated Response

Use moderation actions proportionally:

1. **First offense**: Warning (comment or private message)
2. **Repeated issues**: Lock thread or delete specific messages
3. **Severe violations**: Delete thread or ban user

### 3. Clear Guidelines

Establish and publish community guidelines:

```markdown
# Community Guidelines

## Acceptable Use
- Respectful discussion
- Constructive feedback
- On-topic contributions

## Prohibited
- Harassment or personal attacks
- Spam or commercial content
- Off-topic discussions

## Moderation
Moderators may lock, delete, or pin threads at their discretion.
```

### 4. Moderator Coordination

For multiple moderators:

- Agree on moderation standards
- Communicate about actions (via private channel)
- Review moderation log regularly
- Handle appeals collectively

### 5. Reversible Actions

Use soft delete instead of hard delete:

- Allows appeals and restoration
- Preserves audit trail
- Reduces risk of mistakes

## Testing

**Test File**: `opencontractserver/tests/test_moderation.py`

**Key Test Cases**:

1. **Moderator Creation**:
   - Corpus owner can add moderator
   - Non-owner cannot add moderator
   - Permissions validated

2. **Thread Locking**:
   - Owner can lock
   - Moderator with permission can lock
   - Moderator without permission cannot lock
   - Locked thread prevents new messages

3. **Thread Pinning**:
   - Pinned threads have correct metadata
   - Permission checks work

4. **Message Deletion**:
   - Creator can delete own message
   - Moderator with permission can delete any message
   - Soft delete preserves data

5. **Audit Trail**:
   - ModerationAction created for each action
   - Correct action type, moderator, and reason recorded

Run tests:

```bash
docker compose -f test.yml run django python manage.py test \
    opencontractserver.tests.test_moderation
```

## Future Enhancements

### 1. User Suspension

Temporarily ban users from posting:

```python
class UserSuspension(BaseOCModel):
    user = models.ForeignKey(User)
    corpus = models.ForeignKey(Corpus)
    suspended_by = models.ForeignKey(User)
    reason = models.TextField()
    suspended_until = models.DateTimeField()
```

### 2. Auto-Moderation Rules

Automatic actions based on criteria:

```python
# Auto-lock threads after 90 days of inactivity
# Auto-pin threads with high vote scores
# Auto-flag messages with banned words
```

### 3. Moderation Queue

Review flagged content before taking action:

```python
class ModerationQueue(BaseOCModel):
    message = models.ForeignKey(ChatMessage)
    flagged_by = models.ForeignKey(User)
    reason = models.TextField()
    status = models.CharField(choices=["pending", "approved", "removed"])
```

### 4. Bulk Actions

Moderate multiple items at once, such as all messages of a spam wave with one reason. A mutation takes one message or thread now.

### 5. Moderation Statistics

Track moderation metrics:

```python
# Actions per moderator
# Most common action types
# Response time to flags
# Appeal success rate
```

### 6. Role-Based Permissions

Predefined moderator roles:

```python
MODERATOR_ROLES = {
    "junior": ["lock_threads"],
    "standard": ["lock_threads", "pin_threads", "delete_messages"],
    "senior": ["lock_threads", "pin_threads", "delete_messages", "delete_threads"],
}
```

### 7. Community Flagging

Allow users to report a message with a reason. Moderators would review it in the [queue](#3-moderation-queue).
