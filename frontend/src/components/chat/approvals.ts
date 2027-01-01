import type { ChatMessageProps } from "../widgets/chat/ChatMessage";
import { isOwnedBy, type CreatorRef } from "../../utils/userDisplay";
import { isSameId } from "../../utils/idValidation";
import type { ApprovalStatus, PendingApproval } from "./types";

/** The parts of a stored message that say whether its agent waits for an approval. */
interface StoredMessage {
  id: string;
  state?: string | null;
  data?: unknown;
  /** An agent writes in the name of the person it talks to. */
  creator?: CreatorRef | null;
}

interface StoredRequest {
  state?: string;
  approval_decision?: string;
  pending_tool_call?: PendingApproval["toolCall"];
  requesting_agent?: PendingApproval["requestingAgent"];
  /** On the reply of a mentioned agent */
  pinned?: boolean;
  /** The corpus that the call is about; not stored before */
  corpus_id?: number | null;
}

/**
 * What to show to the person who decides. When the agent of a corpus passes on a call
 * of one of its documents (`ask_document`), that is the inner call, and the document it
 * is about.
 */
export function toPendingApproval(
  messageId: string,
  toolCall: PendingApproval["toolCall"],
  requestingAgent?: PendingApproval["requestingAgent"],
  approvalId?: string
): PendingApproval {
  const approval = {
    messageId,
    requestingAgent: requestingAgent ?? null,
    ...(approvalId && { approvalId }),
  };
  const args = toolCall.arguments;
  const innerName = args?._sub_tool_name;
  if (
    toolCall.name !== "ask_document" ||
    typeof innerName !== "string" ||
    !innerName
  ) {
    return { ...approval, toolCall };
  }
  const { _sub_tool_document: title, document_id: id } = args!;
  const innerArgs = args!._sub_tool_arguments;
  return {
    ...approval,
    toolCall: {
      ...toolCall,
      name: innerName,
      arguments:
        innerArgs && typeof innerArgs === "object"
          ? (innerArgs as Record<string, unknown>)
          : {},
    },
    documentName: title ? String(title) : id != null ? `#${id}` : undefined,
  };
}

/** The approval status of a stored message, if its agent ever asked for one. */
export function storedApprovalStatus(
  message: StoredMessage
): ApprovalStatus | undefined {
  const data = (message.data ?? {}) as StoredRequest;
  const decision = data.approval_decision;
  if (decision === "approved" || decision === "rejected") return decision;
  // `message.state` says "completed" for a message that waits.
  const state = data.state ?? message.state;
  return state?.toLowerCase() === "awaiting_approval" ? "awaiting" : undefined;
}

/**
 * The request that a chat stopped at, from its stored messages (oldest first). One that
 * was left behind by later messages is not brought up again, and nobody is shown what
 * somebody else was asked in a shared chat. What was asked about a document in its
 * corpus is answered there, and not where the document is open without it.
 */
export function storedRequest(
  messages: readonly StoredMessage[],
  viewer: CreatorRef | null,
  corpusId?: string
): PendingApproval | null {
  // What a mentioned agent says is stored after the message that it belongs to.
  const own = messages.filter((m) => !(m.data as StoredRequest | null)?.pinned);
  const last = own[own.length - 1];
  if (!last || storedApprovalStatus(last) !== "awaiting") return null;
  if (last.creator && !isOwnedBy(last.creator, viewer)) return null;
  const data = last.data as StoredRequest;
  const askedIn = data.corpus_id;
  if (askedIn !== undefined && (askedIn !== null || corpusId)) {
    if (!isSameId(askedIn, corpusId)) return null;
  }
  return data.pending_tool_call
    ? toPendingApproval(last.id, data.pending_tool_call, data.requesting_agent)
    : null;
}

/** What the client says in the chat in place of an answer. */
export function assistantReply(
  content: string,
  messageId: string = crypto.randomUUID()
): ChatMessageProps {
  return {
    messageId,
    user: "Assistant",
    content,
    timestamp: new Date().toLocaleString(),
    isAssistant: true,
    isComplete: true,
  };
}
