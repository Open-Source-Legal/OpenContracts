import { toast } from "react-toastify";

/**
 * Say how a mutation ended. A refusal is a normal answer with `ok: false`, so
 * a promise that resolves does not mean that it worked.
 */
export const toastOutcome = (
  result: { ok?: boolean; message?: string } | null | undefined,
  success: string,
  failure: string
) =>
  result?.ok ? toast.success(success) : toast.error(result?.message || failure);
