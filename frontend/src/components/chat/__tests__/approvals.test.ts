import { describe, expect, it } from "vitest";
import {
  assistantReply,
  storedApprovalStatus,
  storedRequest,
  toPendingApproval,
} from "../approvals";
import { toGlobalId } from "../../../utils/idValidation";

const toolCall = { name: "delete_doc", arguments: { document_id: 7 } };

/** As the server stores a message whose agent stopped to ask. */
const waiting = {
  id: toGlobalId("MessageType", 12),
  state: "COMPLETED",
  data: { state: "awaiting_approval", pending_tool_call: toolCall },
};
const plain = {
  id: toGlobalId("MessageType", 13),
  state: "COMPLETED",
  data: {},
};

describe("toPendingApproval", () => {
  it("passes a call on as it is", () => {
    const agent = { slug: "filer", name: "Filer" };
    expect(toPendingApproval("12", toolCall, agent)).toEqual({
      messageId: "12",
      toolCall,
      requestingAgent: agent,
    });
  });

  it("keeps which prompt of an agent it is", () => {
    expect(toPendingApproval("12", toolCall, null, "ab").approvalId).toBe("ab");
  });

  it("shows the inner call of ask_document, and the document", () => {
    const call = (args: Record<string, unknown>) => ({
      name: "ask_document",
      arguments: { document_id: 7, question: "What?", ...args },
    });
    const inner = {
      _sub_tool_name: "add_note",
      _sub_tool_arguments: { title: "Rent" },
    };
    expect(
      toPendingApproval("12", call({ ...inner, _sub_tool_document: "Lease" }))
    ).toMatchObject({
      toolCall: { name: "add_note", arguments: { title: "Rent" } },
      documentName: "Lease",
    });
    expect(toPendingApproval("12", call(inner)).documentName).toBe("#7");
    // A mark on ask_document itself is about that call.
    expect(toPendingApproval("12", call({})).toolCall.name).toBe(
      "ask_document"
    );
  });
});

describe("storedApprovalStatus", () => {
  it("reads the data, because the state of the message says completed", () => {
    expect(storedApprovalStatus(waiting)).toBe("awaiting");
    expect(storedApprovalStatus(plain)).toBeUndefined();
    expect(storedApprovalStatus({ id: "1", data: null })).toBeUndefined();
  });

  it.each(["approved", "rejected"] as const)("knows that it was %s", (word) => {
    const data = {
      ...waiting.data,
      state: "completed",
      approval_decision: word,
    };
    expect(storedApprovalStatus({ ...waiting, data })).toBe(word);
  });
});

describe("storedRequest", () => {
  const me = { id: toGlobalId("UserType", 1) };
  const mine = { ...waiting, creator: me };

  it("is the one that the chat stopped at", () => {
    for (const last of [mine, waiting]) {
      expect(storedRequest([plain, last], me)).toMatchObject({
        messageId: waiting.id,
        toolCall,
      });
    }
  });

  it("is found behind what a mentioned agent said in the same turn", () => {
    const pinned = { ...plain, creator: me, data: { pinned: true } };
    expect(storedRequest([mine, pinned], me)).toMatchObject({ toolCall });
    expect(storedRequest([mine, pinned, plain], me)).toBeNull();
  });

  it("is not for others who read the chat", () => {
    for (const other of [{ id: toGlobalId("UserType", 2) }, null]) {
      expect(storedRequest([plain, mine], other)).toBeNull();
    }
  });

  it("is for the corpus that it is about", () => {
    const asked = (corpus_id: number | null) => [
      { ...mine, data: { ...mine.data, corpus_id } },
    ];
    const [here, there] = [7, 8].map((pk) => toGlobalId("CorpusType", pk));
    expect(storedRequest(asked(7), me, here)).not.toBeNull();
    expect(storedRequest(asked(7), me, there)).toBeNull();
    expect(storedRequest(asked(7), me)).toBeNull();
    expect(storedRequest(asked(null), me, here)).toBeNull();
    expect(storedRequest(asked(null), me)).not.toBeNull();
  });

  it("is none if the chat went on, was decided, or is empty", () => {
    const data = { ...mine.data, approval_decision: "rejected" };
    expect(storedRequest([mine, plain], me)).toBeNull();
    expect(storedRequest([{ ...mine, data }], me)).toBeNull();
    expect(
      storedRequest([{ ...mine, data: { state: "awaiting_approval" } }], me)
    ).toBeNull();
    expect(storedRequest([], me)).toBeNull();
  });
});

it("assistantReply has an ID of its own, unless it gets one", () => {
  expect(assistantReply("a").messageId).not.toBe(assistantReply("a").messageId);
  expect(assistantReply("a", "9")).toMatchObject({
    messageId: "9",
    content: "a",
    isAssistant: true,
    isComplete: true,
  });
});
