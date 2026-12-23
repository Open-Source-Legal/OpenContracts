import { beforeEach, describe, expect, it, vi } from "vitest";
import { toast } from "react-toastify";

import { toastOutcome } from "../mutationOutcome";

vi.mock("react-toastify", () => ({
  toast: { success: vi.fn(), error: vi.fn() },
}));

describe("toastOutcome", () => {
  beforeEach(() => vi.clearAllMocks());

  it("reports success only when the server says so", () => {
    toastOutcome({ ok: true, message: "Success" }, "Deleted", "Not deleted");
    expect(toast.success).toHaveBeenCalledWith("Deleted");
    expect(toast.error).not.toHaveBeenCalled();
  });

  it.each([
    [
      { ok: false, message: "Deleted 1 of 2 documents." },
      "Deleted 1 of 2 documents.",
    ],
    [{ ok: false }, "Not deleted"],
    [null, "Not deleted"],
    [undefined, "Not deleted"],
  ])("explains a refusal: %o", (result, message) => {
    toastOutcome(result, "Deleted", "Not deleted");
    expect(toast.error).toHaveBeenCalledWith(message);
    expect(toast.success).not.toHaveBeenCalled();
  });
});
