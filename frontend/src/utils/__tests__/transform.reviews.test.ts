import { describe, it, expect } from "vitest";
import { cache } from "../../graphql/cache";
import { REJECT_ANNOTATION } from "../../graphql/mutations";
import {
  GET_ANNOTATIONS_FOR_ANALYSIS,
  GetAnnotationsForAnalysisOutput,
} from "../../graphql/queries";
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

describe("review status in the Apollo cache", () => {
  it("follows my review of an annotation a colleague reviewed first", () => {
    const query = {
      query: GET_ANNOTATIONS_FOR_ANALYSIS,
      variables: { analysisId: "analysis-1" },
    };
    const reviewed = (id: string, review: Review, totalCount: number) => ({
      __typename: "AnnotationType",
      id: "annotation-1",
      userFeedback: {
        totalCount,
        edges: [{ node: { __typename: "UserFeedbackType", id, ...review } }],
      },
    });
    const loaded = {
      ...reviewed("colleague", approval, 1),
      annotationLabel: null,
      annotationType: LabelType.TokenLabel,
      page: 0,
      rawText: "Rent",
      linkUrl: null,
      json: {},
      allSourceNodeInRelationship: [],
      allTargetNodeInRelationship: [],
    };
    cache.writeQuery({
      ...query,
      data: {
        analysis: {
          id: "analysis-1",
          analyzer: null,
          fullAnnotationList: [loaded],
        },
      },
    });
    const userFeedback = {
      __typename: "UserFeedbackType",
      id: "mine",
      ...rejection,
      comment: "",
      commentedAnnotation: reviewed("mine", rejection, 2),
    };
    cache.write({
      dataId: "ROOT_MUTATION",
      query: REJECT_ANNOTATION,
      result: { rejectAnnotation: { ok: true, userFeedback } },
    });

    const data = cache.readQuery<GetAnnotationsForAnalysisOutput>(query);
    const [shown] = data!.analysis.fullAnnotationList!;
    const { approved, rejected } = convertToServerAnnotation(shown);
    expect([approved, rejected]).toEqual([false, true]);
  });
});
