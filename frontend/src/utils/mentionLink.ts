import {
  DOCUMENT_CREATOR_PARAM,
  MENTION_PREVIEW_LENGTH,
} from "../assets/configurations/constants";
import type { UnifiedMentionResource } from "../components/threads/hooks/useUnifiedMentionSearch";
import type { MentionedResourceType } from "../types/graphql-api";
import { buildQueryParams, parseRoute } from "./navigationUtils";
import { sanitizeForMention } from "./textSanitization";

export interface MentionLink {
  label: string;
  href: string;
}

interface AddressPart {
  slug: string;
  creator: { slug: string };
}

/**
 * The text and the address that a pick from the @ menu writes into a message.
 *
 * Every reader of the message sees both, whatever they may open. So neither says
 * which corpus a document, annotation or agent is in, unless it is the corpus of
 * the conversation (`corpusId`). `mentionDestination` adds it for those who may
 * read it.
 */
export function buildMentionLink(
  resource: UnifiedMentionResource,
  corpusId?: string
): MentionLink {
  const known = <T extends { id: string }>(corpus?: T | null) =>
    corpus && corpus.id === corpusId ? corpus : undefined;

  switch (resource.type) {
    case "user": {
      const user = resource.user!;
      return {
        label: `@${resource.title}`,
        href: `/users/${user.slug || user.id}`,
      };
    }

    case "corpus": {
      const corpus = resource.corpus!;
      return {
        label: resource.title,
        href: `/c/${corpus.creator.slug}/${corpus.slug}`,
      };
    }

    case "document": {
      const document = resource.document!;
      return {
        label: resource.title,
        href: documentAddress(document, known(document.corpus)),
      };
    }

    case "annotation": {
      const { document, corpus, label, rawText } = resource.annotation!;
      const address = documentAddress(document, known(corpus));
      const labelText = label?.text ?? "Annotation";
      return {
        label: `${annotationPreview(rawText, labelText)} (${labelText})`,
        href: withQuery(address, `ann=${resource.id}&structural=true`),
      };
    }

    case "agent": {
      const agent = resource.agent!;
      const corpus = known(agent.corpus);
      const address = `agents/${encodeURIComponent(agent.slug)}`;
      return {
        label: agent.mentionFormat || `@agent:${agent.slug}`,
        href: corpus
          ? `/c/${corpus.id}/${corpus.slug}/${address}`
          : `/${address}`,
      };
    }
  }
}

/** What the server told this reader about the mention behind `href`. */
export function findMentionedResource(
  href: string,
  resources: MentionedResourceType[]
): MentionedResourceType | undefined {
  return resources.find((resource) => resource.link === href);
}

/**
 * Where a mention leads this reader: through the corpus, if they may read it.
 *
 * A link into a corpus is followed as it is written, like anywhere else, because it
 * can also name the creator and a version. Only an annotation tells more about its
 * document than a link that names no creator.
 */
export function mentionDestination(
  href: string,
  resource?: MentionedResourceType
): string {
  const document =
    resource?.type === "annotation" ? resource.document : resource;
  if (!document?.url || !href.startsWith("/d/")) return href;
  const [, path = "", search = "", hash = ""] =
    href.match(/^([^?#]*)\??([^#]*)(#.*)?$/) ?? [];
  const namesCreator = new URLSearchParams(search).has(DOCUMENT_CREATOR_PARAM);
  const isInCorpus = parseRoute(path).corpusIdent !== undefined;
  if (isInCorpus && (namesCreator || resource?.type !== "annotation"))
    return href;
  // The query names a version, an annotation or a thread.
  return withQuery(document.url, search) + hash;
}

function withQuery(address: string, query: string): string {
  if (!query) return address;
  return `${address}${address.includes("?") ? "&" : "?"}${query}`;
}

function documentAddress(document: AddressPart, corpus?: AddressPart): string {
  return corpus
    ? `/d/${corpus.creator.slug}/${corpus.slug}/${document.slug}` +
        buildQueryParams({ documentCreator: document.creator.slug })
    : `/d/${document.creator.slug}/${document.slug}`;
}

function annotationPreview(rawText: string | null, labelText: string): string {
  const text = rawText ? sanitizeForMention(rawText) : "";
  if (!text) return `[${labelText}]`;
  return text.length > MENTION_PREVIEW_LENGTH
    ? `"${text.substring(0, MENTION_PREVIEW_LENGTH)}…"`
    : `"${text}"`;
}
