/**
 * GraphQL mock builders for `FieldsetModal` Playwright CT tests.
 *
 * Split into a separate module from `FieldsetModalTestWrapper.tsx` because
 * Playwright CT's babel plugin requires that wrapper files only export
 * mountable components.
 */
import { MockedResponse } from "@apollo/client/testing";
import { REQUEST_DELETE_COLUMN } from "../src/graphql/mutations";
import { REQUEST_GET_FIELDSET } from "../src/graphql/queries";
import { FieldsetType, ColumnType } from "../src/types/graphql-api";
import { DEFAULT_EXTRACT_TASK_NAME } from "../src/components/widgets/modals/CreateColumnModal";

export { DEFAULT_EXTRACT_TASK_NAME };

export const buildDeleteColumnMock = (
  id: string,
  ok: boolean,
  message: string
): MockedResponse => ({
  request: { query: REQUEST_DELETE_COLUMN, variables: { id } },
  result: {
    data: { deleteColumn: { ok, message, deletedId: ok ? id : null } },
  },
});

export const buildGetFieldsetMock = (
  id: string,
  payload: Partial<FieldsetType> & {
    fullColumnList?: ColumnType[];
  }
): MockedResponse => ({
  request: { query: REQUEST_GET_FIELDSET, variables: { id } },
  result: {
    data: {
      fieldset: {
        __typename: "FieldsetType",
        id,
        name: payload.name ?? "Test Fieldset",
        description: payload.description ?? "",
        inUse: payload.inUse ?? false,
        creator: { __typename: "UserType", id: "u1", username: "alice" },
        fullColumnList: (payload.fullColumnList ?? []).map((col) => ({
          __typename: "ColumnType",
          mustContainText: null,
          extractIsList: false,
          instructions: "",
          matchText: "",
          limitToLabel: "",
          query: "",
          taskName: DEFAULT_EXTRACT_TASK_NAME,
          outputType: "str",
          ...col,
        })),
      },
    },
  },
});
