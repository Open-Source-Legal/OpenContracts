export type ParsedJsonContainer =
  { value: object; error?: undefined } | { value?: undefined; error: string };

/** Parses text that must hold a JSON object or array. */
export const parseJsonContainer = (text: string): ParsedJsonContainer => {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch (e) {
    return { error: (e as Error).message };
  }
  return typeof parsed === "object" && parsed !== null
    ? { value: parsed }
    : { error: "Enter a JSON object or array." };
};
