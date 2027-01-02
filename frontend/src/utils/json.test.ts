import { describe, expect, it } from "vitest";
import { parseJsonContainer } from "./json";

describe("parseJsonContainer", () => {
  it("returns objects and arrays", () => {
    expect(parseJsonContainer('{"a":{"b":1}}').value).toEqual({ a: { b: 1 } });
    expect(parseJsonContainer('["x",2]').value).toEqual(["x", 2]);
  });

  it("reports malformed JSON", () => {
    const result = parseJsonContainer('{"a":');
    expect(result.value).toBeUndefined();
    expect(result.error).toBeTruthy();
  });

  it.each(["1", '"text"', "true", "null"])(
    "rejects the bare value %s",
    (text) => {
      expect(parseJsonContainer(text)).toEqual({
        error: "Enter a JSON object or array.",
      });
    }
  );
});
