/**
 * Test wrapper for MarkdownMessageRenderer mention tests
 */
import React from "react";
import { MockedProvider } from "@apollo/client/testing";
import { Provider } from "jotai";
import { MemoryRouter, useLocation } from "react-router-dom";
import { MarkdownMessageRenderer } from "../src/components/threads/MarkdownMessageRenderer";
import type { MentionedResourceType } from "../src/types/graphql-api";

interface MentionTestWrapperProps {
  content: string;
  mentionedResources?: MentionedResourceType[];
}

/** Shows where a click led. */
const Address = () => {
  const { pathname, search } = useLocation();
  return <output data-testid="address">{pathname + search}</output>;
};

export const MentionTestWrapper: React.FC<MentionTestWrapperProps> = ({
  content,
  mentionedResources,
}) => {
  return (
    <MockedProvider mocks={[]} addTypename={false}>
      <Provider>
        <MemoryRouter initialEntries={["/test"]}>
          <div style={{ padding: "20px" }}>
            <MarkdownMessageRenderer
              content={content}
              mentionedResources={mentionedResources}
            />
            <Address />
          </div>
        </MemoryRouter>
      </Provider>
    </MockedProvider>
  );
};
