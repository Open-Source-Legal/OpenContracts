import React from "react";
import {
  ApolloClient,
  ApolloLink,
  ApolloProvider,
  InMemoryCache,
  Observable,
} from "@apollo/client";
import { CorpusMemory } from "../src/components/corpuses/CorpusMemory";
import type { CorpusMemoryChange } from "../src/graphql/corpusMemory";

type Kind = "personal" | "shared";

export interface CorpusMemoryTestWrapperProps {
  /** Owner may edit both memories, a reader only their own, a visitor none. */
  viewer?: "owner" | "reader" | "visitor" | "stranger";
  /** The shared memory is closed to the viewer. */
  sharedClosed?: boolean;
  enabled?: boolean;
  personal?: string;
  shared?: string;
  sharedHistory?: CorpusMemoryChange[];
  /** An agent adds this to the private notes just before the first save. */
  agentAddsFirst?: string;
  failing?: "load" | "history" | "save" | "refresh";
}

/**
 * A stand-in for the memory API that keeps state, so a test can edit a memory
 * and then see what the server says about it.
 */
const createMemoryServer = ({
  viewer = "owner",
  sharedClosed = false,
  enabled = true,
  personal = "",
  shared = "",
  sharedHistory = [],
  agentAddsFirst,
  failing,
}: CorpusMemoryTestWrapperProps) => {
  const text: Record<Kind, string> = { personal, shared };
  const version: Record<Kind, number> = { personal: 1, shared: 1 };
  const history: Record<Kind, CorpusMemoryChange[]> = {
    personal: [],
    shared: sharedHistory,
  };
  let pendingAgentNote = agentAddsFirst;
  let saveReceived = false;

  const write = (kind: Kind, next: string, byAgent: boolean) => {
    const marked = (mark: string, value: string) =>
      value ? value.split("\n").map((line) => mark + line) : [];
    version[kind] += 1;
    history[kind] = [
      {
        id: `${kind}-${version[kind]}`,
        author: { id: "USER1", slug: "olivia" },
        byAgent,
        created: "2026-12-21T12:00:00Z",
        diff: ["@@", ...marked("-", text[kind]), ...marked("+", next)].join(
          "\n"
        ),
      },
      ...history[kind],
    ];
    text[kind] = next;
  };

  const memory = (kind: Kind) => ({
    __typename: "CorpusMemory",
    content: text[kind],
    version: `v${version[kind]}`,
    canEdit: viewer === "owner" || (viewer === "reader" && kind === "personal"),
  });

  const respond = (name: string, variables: Record<string, any>) => {
    const kind: Kind = variables.personal ? "personal" : "shared";
    switch (name) {
      case "GetCorpusMemory":
        if (failing === "load" || (failing === "refresh" && saveReceived)) {
          throw new Error("Network down");
        }
        return {
          corpusMemory:
            viewer === "stranger"
              ? null
              : {
                  __typename: "CorpusMemories",
                  enabled,
                  shared: sharedClosed ? null : memory("shared"),
                  personal: viewer === "visitor" ? null : memory("personal"),
                },
        };
      case "GetCorpusMemoryHistory":
        if (failing === "history") throw new Error("Network down");
        return {
          corpusMemoryHistory: history[kind].map((change) => ({
            __typename: "CorpusMemoryRevision",
            ...change,
            author: change.author && {
              __typename: "UserType",
              ...change.author,
            },
          })),
        };
      case "UpdateCorpusMemory": {
        if (failing === "save") throw new Error("Network down");
        saveReceived = true;
        if (pendingAgentNote) {
          write("personal", `${text.personal}\n${pendingAgentNote}`, true);
          pendingAgentNote = undefined;
        }
        const ok = variables.baseVersion === `v${version[kind]}`;
        if (ok) write(kind, variables.content, false);
        return {
          updateCorpusMemory: {
            __typename: "UpdateCorpusMemory",
            ok,
            message: ok
              ? "Memory saved."
              : "This memory changed while you were editing.",
          },
        };
      }
      default:
        throw new Error(`Unexpected operation ${name}`);
    }
  };

  return new ApolloLink(
    ({ operationName, variables }) =>
      new Observable((observer) => {
        try {
          observer.next({ data: respond(operationName, variables) });
          observer.complete();
        } catch (error) {
          observer.error(error);
        }
      })
  );
};

export const CorpusMemoryTestWrapper: React.FC<CorpusMemoryTestWrapperProps> = (
  props
) => {
  const [client] = React.useState(
    () =>
      new ApolloClient({
        cache: new InMemoryCache(),
        link: createMemoryServer(props),
      })
  );
  return (
    <ApolloProvider client={client}>
      <CorpusMemory corpusId="corpus-1" />
    </ApolloProvider>
  );
};
