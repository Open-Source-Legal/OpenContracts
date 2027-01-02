# Using Corpus Actions

Corpus Actions automate processing when specific events occur in a corpus. You can configure three types of actions:

1. **Fieldset-based Extractions** - Extract structured data using fieldsets
2. **Analyzer-based Analyses** - Run classification or annotation analyzers
3. **Agent-based Actions** - Invoke AI agents with pre-authorized tools

> **Tip:** Agent-based actions can now *delegate* to fieldset extracts and
> analyzer runs through the
> `start_extract` / `start_analysis` tools (see
> [LLM tools docs](../architecture/llms/README.md#extract--analyzer-tools)).
> This lets a single agent action read a new document, decide what it is,
> and then queue the appropriate configured extract — without having to
> hard-code one specific Fieldset on the action itself. Add the tools to
> the action's `pre_authorized_tools` (e.g. `["start_extract"]`) to skip
> approval prompts in the automation path.

> What an agent may do without anyone watching is described under
> [unattended runs](../architecture/llms/README.md#unattended-runs).

## Trigger Types

| Trigger | Event | Supported Actions |
|---------|-------|-------------------|
| `add_document` | Document added to corpus | Fieldset, Analyzer, Agent |
| `edit_document` | None yet, see below | Fieldset, Analyzer, Agent |
| `new_thread` | Discussion thread created | Agent only |
| `new_message` | Message posted to thread | Agent only |

> **Note**: An action can be set to `edit_document`, but nothing fires that trigger yet. A new
> version of a document counts as added, so it fires `add_document`.

> **Note**: Thread and message triggers are designed for AI-powered moderation workflows. See the [walkthrough guide](../walkthrough/step-9-corpus-actions.md) for detailed examples.

## Important: Deferred Execution

Corpus actions automatically wait for documents to be fully processed (parsed, thumbnailed) before executing. This ensures that agent tools like `load_document_text` have access to complete document content.

- **New uploads**: Actions trigger after parsing completes
- **Existing documents**: Actions trigger immediately when added to corpus

## Via the GUI

For Corpuses you *own*, you can go to the Corpus settings tab and view configured actions or configure new actions.

### Action List View

The settings tab shows all configured actions with their type, trigger, status, and task instructions:

![Corpus Actions List](../assets/images/screenshots/auto/corpus-actions--list-view--with-actions.png)

### Creating a New Action

Click **Add Action** to open the creation modal. The default view shows fieldset configuration:

![Create Action - Fieldset](../assets/images/screenshots/auto/corpus-actions--create-modal--fieldset-config.png)

Switch to **Analyzer** for classification actions:

![Create Action - Analyzer](../assets/images/screenshots/auto/corpus-actions--create-modal--analyzer-config.png)

Switch to **Agent** for AI-powered actions with pre-authorized tools:

![Create Action - Agent](../assets/images/screenshots/auto/corpus-actions--create-modal--existing-agent-document.png)

### Thread Moderation Actions

For thread/message triggers, a quick-create moderator mode is available with pre-selected moderation tools:

![Create Action - Thread Moderator](../assets/images/screenshots/auto/corpus-actions--create-modal--agent-thread-quick.png)

Or select an existing agent configuration:

![Create Action - Existing Agent](../assets/images/screenshots/auto/corpus-actions--create-modal--agent-thread-existing.png)

## Via API

### 1. Querying Document Actions

`documentCorpusActions` returns the actions of a corpus, together with the extracts and
analyses that have this document. Without `corpusId` it returns no actions, and the extracts
and analyses of every corpus.

```graphql
query GetDocumentActions($documentId: ID!, $corpusId: ID) {
  documentCorpusActions(documentId: $documentId, corpusId: $corpusId) {
    corpusActions {
      id
      name
      trigger
      disabled
      runOnAllCorpuses
      fieldset {
        id
        name
      }
      analyzer {
        id
        description
      }
      agentConfig {
        id
        name
        systemInstructions
      }
      taskInstructions
      preAuthorizedTools
    }
    extracts {
      id
      name
    }
    analysisRows {
      id
      analysis {
        id
      }
    }
  }
}
```

What agents answered is in `agentActionResults`, see
[below](#3-querying-agent-action-results).

### 2. Creating Corpus Actions

Use the `createCorpusAction` mutation. An action fills a fieldset, runs an analyzer, or has an
agent follow `taskInstructions`. The agent is the one in `agentConfigId`, a new one
(`createAgentInline`), or none in particular.

#### Fieldset-based Action

Run data extraction when documents are added:

```graphql
mutation CreateFieldsetAction {
  createCorpusAction(
    corpusId: "Q29ycHVzVHlwZTox"
    trigger: "add_document"
    name: "Extract Contract Data"
    fieldsetId: "RmllbGRzZXRUeXBlOjE="
    disabled: false
  ) {
    ok
    message
    obj {
      id
      name
      trigger
    }
  }
}
```

#### Analyzer-based Action

Run analysis when documents are added:

```graphql
mutation CreateAnalyzerAction {
  createCorpusAction(
    corpusId: "Q29ycHVzVHlwZTox"
    trigger: "add_document"
    name: "Classify Document Type"
    analyzerId: "QW5hbHl6ZXJUeXBlOjE="
    disabled: false
  ) {
    ok
    message
    obj {
      id
      name
      trigger
    }
  }
}
```

#### Agent-based Action

Invoke an AI agent with pre-authorized tools:

```graphql
mutation CreateAgentAction {
  createCorpusAction(
    corpusId: "Q29ycHVzVHlwZTox"
    trigger: "add_document"
    name: "Auto-Generate Summary"
    agentConfigId: "QWdlbnRDb25maWd1cmF0aW9uVHlwZTox"
    taskInstructions: """
      Analyze this document and create a comprehensive summary.

      1. Use load_document_text to read the full content
      2. Identify the document type, key parties, and main topics
      3. Use update_document_summary to save a 3-5 sentence summary

      Focus on: document purpose, key terms, important dates, and parties involved.
    """
    preAuthorizedTools: ["load_document_text", "load_document_summary", "update_document_summary"]
    disabled: false
  ) {
    ok
    message
    obj {
      id
      name
      taskInstructions
      preAuthorizedTools
    }
  }
}
```

An agent has the tools of its configuration, or the defaults for the trigger if that lists none
(`opencontractserver/constants/corpus_actions.py::DEFAULT_TOOLS_BY_TRIGGER`).
`preAuthorizedTools` adds none. It says which of them may run without approval. Left empty, all
of them may, except for the ones that the agent lists in `permissionRequiredTools`.

### Input Parameters

| Parameter | Required | Description |
|-----------|----------|-------------|
| `corpusId` | Yes | The corpus to attach the action to |
| `trigger` | Yes | One of: `"add_document"`, `"edit_document"`, `"new_thread"`, `"new_message"` |
| `name` | No | Custom name (defaults to "Corpus Action") |
| `fieldsetId` | One at most | Fieldset for data extraction (document triggers only) |
| `analyzerId` | One at most | Analyzer for classification/annotation (document triggers only) |
| `agentConfigId` | One at most | Agent configuration for AI processing |
| `createAgentInline` | One at most | Makes an agent of this corpus from the `inlineAgent…` arguments. For thread and message triggers it takes moderation tools only |
| `taskInstructions` | For agents | What the agent should do. Without any of the four above, it is enough on its own. Refused for a fieldset or analyzer |
| `preAuthorizedTools` | No | Tools pre-approved for automated execution |
| `disabled` | No | Whether action is initially disabled |
| `runOnAllCorpuses` | No | Run on all corpuses (admin only) |

> **Note**: Thread/message triggers (`new_thread`, `new_message`) only support agent-based actions.

### Permissions

- Creating an action requires **CRUD** on the corpus and **READ** on the
  selected fieldset, analyzer or agent configuration. A resource tied to one
  corpus can only run there.
- Automatic actions require an active installer who still has **READ** and
  **UPDATE** on the corpus and access to the configured resource. Only active
  site administrators can install or maintain actions that run on all corpuses.
- Batch runs require **READ** on the action and **READ** and **UPDATE** on
  the corpus. Only current documents the runner can read independently count
  toward a batch. Agent workers recheck access before running queued jobs.
- Uploading a document does not grant access to the accumulating extract.
  For new extracts, the action installer owns local results and the target
  corpus owner owns results from an action that runs on all corpuses.

### Error Handling

The mutation returns:
- `ok`: Boolean indicating success
- `message`: Description of the result or error
- `obj`: The created CorpusAction if successful, null if failed

`opencontractserver/corpuses/services/corpus_actions.py::CorpusActionService.create_action`
words the refusals. Common ones:

| Message | Cause |
|---------|-------|
| "You don't have permission to create actions on this corpus" | No CRUD on the corpus, or no such corpus |
| "Only one of fieldset_id, analyzer_id, agent_config_id, or create_agent_inline can be provided" | More than one of them |
| "Provide one of: fieldset_id, analyzer_id, agent_config_id, create_agent_inline, or task_instructions" | None of them |
| "task_instructions is required for agent actions" | An agent without a task |
| "Agent configuration not found" | No READ on the agent, or no such agent |
| "Resource unavailable for this action scope." | The fieldset, analyzer or agent belongs to another corpus, or the analyzer is switched off |

### 3. Querying Agent Action Results

For agent-based actions, you can query execution results:

```graphql
query GetAgentResults($corpusActionId: ID!) {
  agentActionResults(corpusActionId: $corpusActionId) {
    edges {
      node {
        id
        document {
          id
          title
        }
        status
        agentResponse
        toolsExecuted
        startedAt
        completedAt
        errorMessage
      }
    }
  }
}
```

`documentId` and `status` narrow the results down. The `status` argument is a string in lower
case, such as `"completed"`.

Result statuses:
- `PENDING` - Queued for execution
- `RUNNING` - Currently executing
- `COMPLETED` - Successfully finished
- `FAILED` - Execution failed (see `errorMessage`)

`corpusActionExecutions` lists the runs of all three kinds of actions, including skipped ones.

## Common Use Cases

### Auto-Summarization

```graphql
mutation {
  createCorpusAction(
    corpusId: "..."
    trigger: "add_document"
    name: "Auto-Summarize"
    agentConfigId: "..."
    taskInstructions: "Read this document and create a concise summary highlighting key points."
    preAuthorizedTools: ["load_document_text", "update_document_summary"]
  ) { ok }
}
```

### Auto-Annotation

```graphql
mutation {
  createCorpusAction(
    corpusId: "..."
    trigger: "add_document"
    name: "Annotate Key Passages"
    agentConfigId: "..."
    taskInstructions: "Find the title, the parties and the governing law, and annotate each with a label of that name."
    preAuthorizedTools: ["load_document_text", "add_annotations_from_exact_strings"]
  ) { ok }
}
```

### Thread Moderation

Automatically moderate new messages in discussion threads:

```graphql
mutation {
  createCorpusAction(
    corpusId: "..."
    trigger: "new_message"
    name: "Auto-Moderate Messages"
    agentConfigId: "..."
    taskInstructions: """
      You are a thread moderator. Review the new message for policy compliance.

      1. Use get_thread_context to understand the discussion
      2. Use get_message_content to read the new message
      3. If the message violates guidelines, use delete_message
      4. If the thread is going off-topic, consider using lock_thread
      5. Optionally respond with add_thread_message if helpful
    """
    preAuthorizedTools: [
      "get_thread_context",
      "get_thread_messages",
      "get_message_content",
      "add_thread_message",
      "lock_thread",
      "unlock_thread",
      "delete_message",
      "pin_thread",
      "unpin_thread"
    ]
  ) { ok }
}
```

### Auto-Respond to New Threads

Automatically greet users when they create discussion threads:

```graphql
mutation {
  createCorpusAction(
    corpusId: "..."
    trigger: "new_thread"
    name: "Welcome New Threads"
    agentConfigId: "..."
    taskInstructions: """
      A new discussion thread has been created. Welcome the user and provide
      any relevant context about the corpus or discussion guidelines.

      Use add_thread_message to post a welcome message.
    """
    preAuthorizedTools: ["get_thread_context", "add_thread_message"]
  ) { ok }
}
```

## Related Documentation

- [CorpusAction System Architecture](../architecture/opencontract-corpus-actions.md)
- [Agent-Based Corpus Actions Design](../architecture/agent_corpus_actions_design.md)
- [LLM Framework](../architecture/llms/README.md)
