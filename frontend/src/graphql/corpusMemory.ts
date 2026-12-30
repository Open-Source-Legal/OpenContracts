import { gql } from "@apollo/client";

/** One memory, as the viewer may see it. */
export interface CorpusMemoryState {
  /** Markdown. Empty when nothing is recorded. */
  content: string;
  /** Identifies the text. An edit sends it back so it cannot overwrite unseen changes. */
  version: string;
  canEdit: boolean;
}

export interface GetCorpusMemoryOutput {
  /** Null when the viewer cannot read the corpus. */
  corpusMemory: {
    enabled: boolean;
    /** Null when it is closed to the viewer, who can read the corpus otherwise. */
    shared: CorpusMemoryState | null;
    /** The viewer's own. Null for visitors without an account. */
    personal: CorpusMemoryState | null;
  } | null;
}

export const GET_CORPUS_MEMORY = gql`
  query GetCorpusMemory($corpusId: ID!) {
    corpusMemory(corpusId: $corpusId) {
      enabled
      shared {
        content
        version
        canEdit
      }
      personal {
        content
        version
        canEdit
      }
    }
  }
`;

export interface CorpusMemoryChange {
  id: string;
  /** Null when the account was deleted. */
  author: { id: string; slug: string | null } | null;
  byAgent: boolean;
  created: string;
  /** Unified diff without context: lines start with "-", "+" or "@". */
  diff: string;
}

export interface GetCorpusMemoryHistoryInput {
  corpusId: string;
  personal: boolean;
}

export interface GetCorpusMemoryHistoryOutput {
  corpusMemoryHistory: CorpusMemoryChange[];
}

export const GET_CORPUS_MEMORY_HISTORY = gql`
  query GetCorpusMemoryHistory($corpusId: ID!, $personal: Boolean!) {
    corpusMemoryHistory(corpusId: $corpusId, personal: $personal) {
      id
      author {
        id
        slug
      }
      byAgent
      created
      diff
    }
  }
`;

export interface UpdateCorpusMemoryInput {
  corpusId: string;
  personal: boolean;
  content: string;
  baseVersion: string;
}

export interface UpdateCorpusMemoryOutput {
  updateCorpusMemory: { ok: boolean; message: string };
}

export const UPDATE_CORPUS_MEMORY = gql`
  mutation UpdateCorpusMemory(
    $corpusId: ID!
    $personal: Boolean!
    $content: String!
    $baseVersion: String!
  ) {
    updateCorpusMemory(
      corpusId: $corpusId
      personal: $personal
      content: $content
      baseVersion: $baseVersion
    ) {
      ok
      message
    }
  }
`;
