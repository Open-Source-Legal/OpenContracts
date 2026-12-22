/**
 * CorpusMemory: what agents remember about a corpus.
 *
 * Shows the viewer's private notes and the memory shared by everyone on the
 * corpus. The server decides what each viewer may read and edit; this only
 * reflects its answer. Every saved change appears in that memory's history.
 */
import React, { useState } from "react";
import { useMutation, useQuery } from "@apollo/client";
import { Button, Textarea } from "@os-legal/ui";
import styled from "styled-components";

import {
  CorpusMemoryChange,
  CorpusMemoryState,
  GET_CORPUS_MEMORY,
  GET_CORPUS_MEMORY_HISTORY,
  GetCorpusMemoryHistoryInput,
  GetCorpusMemoryHistoryOutput,
  GetCorpusMemoryOutput,
  UPDATE_CORPUS_MEMORY,
  UpdateCorpusMemoryInput,
  UpdateCorpusMemoryOutput,
} from "../../graphql/corpusMemory";
import { OS_LEGAL_COLORS } from "../../assets/configurations/osLegalStyles";
import { formatDateTime } from "../../utils/formatters";
import { getCreatorDisplay } from "../../utils/userDisplay";
import { SafeMarkdown } from "../knowledge_base/markdown/SafeMarkdown";
import { ErrorMessage, InfoMessage, LoadingState } from "../widgets/feedback";

const Page = styled.div`
  width: 100%;
  max-width: 760px;
  margin: 0 auto;
  padding: 2.5rem 1.5rem;
  display: flex;
  flex-direction: column;
  gap: 3rem;
  color: ${OS_LEGAL_COLORS.textPrimary};
`;

const SectionHeader = styled.div`
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 1rem;
  margin-bottom: 1rem;

  h3 {
    margin: 0 0 0.25rem;
    font-size: 1.125rem;
    font-weight: 600;
  }
`;

const Quiet = styled.p`
  margin: 0;
  color: ${OS_LEGAL_COLORS.textSecondary};
  font-size: 0.875rem;
  line-height: 1.5;
`;

const MemoryBody = styled.div`
  font-size: 0.9375rem;
  line-height: 1.6;
  overflow-wrap: anywhere;

  h1,
  h2,
  h3 {
    margin: 1.25rem 0 0.5rem;
    font-size: 0.9375rem;
    font-weight: 600;
  }

  ul,
  ol {
    margin: 0;
    padding-left: 1.25rem;
  }

  /* Agents separate some entries with a blank line. Space them all alike. */
  li > p {
    margin: 0;
  }

  > :first-child {
    margin-top: 0;
  }

  > :last-child {
    margin-bottom: 0;
  }
`;

const Actions = styled.div`
  display: flex;
  gap: 0.5rem;
  margin-top: 0.75rem;
`;

const HistoryToggle = styled(Button)`
  margin-top: 0.75rem;
`;

const HistoryList = styled.ol`
  list-style: none;
  margin: 0.75rem 0 0;
  padding: 0;
  max-height: 24rem;
  overflow-y: auto;
  font-size: 0.875rem;

  li + li {
    margin-top: 1.25rem;
  }

  time {
    margin-left: 0.5rem;
    color: ${OS_LEGAL_COLORS.textSecondary};
  }

  ins,
  del {
    display: flex;
    margin-top: 0.25rem;
    text-decoration: none;

    &::before {
      flex: 0 0 1.25rem;
      color: ${OS_LEGAL_COLORS.textSecondary};
    }

    span {
      overflow-wrap: anywhere;
    }
  }

  ins::before {
    content: "+";
  }

  del::before {
    content: "−";
  }

  del span {
    color: ${OS_LEGAL_COLORS.textSecondary};
    text-decoration: line-through;
  }
`;

const SAVED_BUT_NOT_REFRESHED =
  "Your change was saved, but it could not be loaded again. Reload the page to see it.";

const COPY = {
  personal: {
    title: "Your private notes",
    intro:
      "What your agent has learned from your own chats here. Only you and your agent can read them, including an assistant you sign in over MCP.",
  },
  shared: {
    title: "Shared memory",
    intro:
      "Everyone who can open this corpus can read this, and every agent working with it uses it.",
  },
};

function describeAuthor(
  { author, byAgent }: CorpusMemoryChange,
  personal: boolean
): string {
  if (personal) return byAgent ? "Your agent" : "You";
  const name = author ? getCreatorDisplay(author) : "Deleted account";
  return byAgent ? `${name}, through an agent` : name;
}

const MemoryHistory: React.FC<GetCorpusMemoryHistoryInput> = ({
  corpusId,
  personal,
}) => {
  const { data, error } = useQuery<
    GetCorpusMemoryHistoryOutput,
    GetCorpusMemoryHistoryInput
  >(GET_CORPUS_MEMORY_HISTORY, {
    variables: { corpusId, personal },
    fetchPolicy: "network-only",
  });

  if (error) return <ErrorMessage>Could not load the history.</ErrorMessage>;
  if (!data) return <LoadingState size="sm" message="Loading history..." />;
  if (data.corpusMemoryHistory.length === 0) {
    return <Quiet>No changes recorded yet.</Quiet>;
  }
  return (
    <HistoryList>
      {data.corpusMemoryHistory.map((change) => (
        <li key={change.id}>
          <strong>{describeAuthor(change, personal)}</strong>
          <time dateTime={change.created}>
            {formatDateTime(change.created)}
          </time>
          {change.diff
            .split("\n")
            .filter((line) => /^[+-]\s*\S/.test(line))
            .map((line, index) => {
              const Change = line[0] === "+" ? "ins" : "del";
              return (
                <Change key={index}>
                  <span>{line.slice(1)}</span>
                </Change>
              );
            })}
        </li>
      ))}
    </HistoryList>
  );
};

interface MemorySectionProps {
  corpusId: string;
  kind: "personal" | "shared";
  memory: CorpusMemoryState;
  /** Fetch this memory again and return what it says now. */
  reload: () => Promise<CorpusMemoryState | null | undefined>;
}

const MemorySection: React.FC<MemorySectionProps> = ({
  corpusId,
  kind,
  memory,
  reload,
}) => {
  const personal = kind === "personal";
  const { title, intro } = COPY[kind];
  // The text being edited and the version it is based on. Null when reading.
  const [draft, setDraft] = useState<{
    text: string;
    baseVersion: string;
  } | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showHistory, setShowHistory] = useState(false);
  const [updateMemory] = useMutation<
    UpdateCorpusMemoryOutput,
    UpdateCorpusMemoryInput
  >(UPDATE_CORPUS_MEMORY);

  const stopEditing = () => {
    setDraft(null);
    setError(null);
  };

  const save = async () => {
    if (!draft) return;
    setSaving(true);
    setError(null);
    try {
      const { data } = await updateMemory({
        variables: {
          corpusId,
          personal,
          content: draft.text,
          baseVersion: draft.baseVersion,
        },
      });
      // The answer to the save stands whether or not this refresh works.
      const latest = await reload().catch(() => null);
      if (data?.updateCorpusMemory.ok) {
        stopEditing();
        if (!latest) setError(SAVED_BUT_NOT_REFRESHED);
        return;
      }
      // Keep the text. If the memory changed underneath it, the message says
      // so, and saving again is then a decision to replace that version.
      setError(data?.updateCorpusMemory.message ?? "Could not save.");
      if (latest) setDraft({ ...draft, baseVersion: latest.version });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not save.");
    } finally {
      setSaving(false);
    }
  };

  const errorMessage = error && (
    <ErrorMessage style={{ marginTop: "0.75rem" }}>{error}</ErrorMessage>
  );

  return (
    <section aria-label={title}>
      <SectionHeader>
        <div>
          <h3>{title}</h3>
          <Quiet>{intro}</Quiet>
        </div>
        {memory.canEdit && !draft && (
          <Button
            variant="secondary"
            size="sm"
            aria-label={`Edit ${title.toLowerCase()}`}
            onClick={() =>
              setDraft({ text: memory.content, baseVersion: memory.version })
            }
          >
            Edit
          </Button>
        )}
      </SectionHeader>

      {draft ? (
        <>
          <Textarea
            fullWidth
            autoFocus
            rows={12}
            aria-label={title}
            value={draft.text}
            disabled={saving}
            onChange={(e) => setDraft({ ...draft, text: e.target.value })}
          />
          {errorMessage}
          <Actions>
            <Button variant="primary" size="sm" onClick={save} loading={saving}>
              Save
            </Button>
            <Button
              variant="ghost"
              size="sm"
              onClick={stopEditing}
              disabled={saving}
            >
              Cancel
            </Button>
          </Actions>
        </>
      ) : (
        <>
          <MemoryBody>
            {memory.content ? (
              <SafeMarkdown>{memory.content}</SafeMarkdown>
            ) : (
              <Quiet>Nothing recorded yet.</Quiet>
            )}
          </MemoryBody>
          {errorMessage}
        </>
      )}

      {/* The server gives the history only to people who can edit. */}
      {memory.canEdit && (
        <>
          <HistoryToggle
            variant="link"
            size="sm"
            aria-expanded={showHistory}
            onClick={() => setShowHistory(!showHistory)}
          >
            {showHistory ? "Hide history" : "Show history"}
          </HistoryToggle>
          {showHistory && (
            // Keyed by version, so a change to the memory loads its entry.
            <MemoryHistory
              key={memory.version}
              corpusId={corpusId}
              personal={personal}
            />
          )}
        </>
      )}
    </section>
  );
};

export const CorpusMemory: React.FC<{ corpusId: string }> = ({ corpusId }) => {
  // Agents add to memory in the background, so never settle for the cache.
  const { data, error, refetch } = useQuery<
    GetCorpusMemoryOutput,
    { corpusId: string }
  >(GET_CORPUS_MEMORY, {
    variables: { corpusId },
    fetchPolicy: "cache-and-network",
  });

  if (error && !data) {
    return (
      <Page>
        <ErrorMessage>Could not load this corpus's memory.</ErrorMessage>
      </Page>
    );
  }
  if (!data) return <LoadingState message="Loading memory..." />;
  if (!data.corpusMemory) {
    return (
      <Page>
        <InfoMessage>This corpus's memory is not available to you.</InfoMessage>
      </Page>
    );
  }

  const memories = data.corpusMemory;
  return (
    <Page data-testid="corpus-memory">
      {!memories.enabled && (
        <InfoMessage>
          Agent memory is off for this corpus. Agents neither use nor add to
          what is here.
        </InfoMessage>
      )}
      {(["personal", "shared"] as const).map((kind) => {
        const memory = memories[kind];
        return (
          memory && (
            <MemorySection
              key={kind}
              corpusId={corpusId}
              kind={kind}
              memory={memory}
              reload={async () => (await refetch()).data.corpusMemory?.[kind]}
            />
          )
        );
      })}
    </Page>
  );
};
