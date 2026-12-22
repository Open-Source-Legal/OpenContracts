import { describe, it, expect } from "vitest";
import { convertToServerAnnotation } from "../transform";
import { LabelType, RawServerAnnotationType } from "../../types/graphql-api";

type Review = { approved: boolean; rejected: boolean };

const status = (...reviews: Review[]) => {
  const annotation = convertToServerAnnotation({
    id: "annotation-1",
    page: 0,
    rawText: "Rent",
    structural: false,
    json: {},
    myPermissions: [],
    annotationLabel: {
      id: "label-1",
      text: "Term",
      labelType: LabelType.TokenLabel,
    },
    userFeedback: {
      edges: reviews.map((review, index) => ({
        node: { id: `review-${index}`, ...review },
      })),
    },
  } as unknown as RawServerAnnotationType);
  return [annotation.approved, annotation.rejected];
};

const approval = { approved: true, rejected: false };
const rejection = { approved: false, rejected: true };

describe("convertToServerAnnotation() - review status", () => {
  it("has no status before the first review", () => {
    expect(status()).toEqual([false, false]);
  });

  it("shows a single review", () => {
    expect(status(approval)).toEqual([true, false]);
    expect(status(rejection)).toEqual([false, true]);
  });

  it("shows the latest of several reviews", () => {
    expect(status(approval, rejection)).toEqual([false, true]);
    expect(status(rejection, approval)).toEqual([true, false]);
  });
});
