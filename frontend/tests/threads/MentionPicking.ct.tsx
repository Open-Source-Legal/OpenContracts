import { test, expect } from "../utils/coverage";
import { GET_THREAD_DETAIL } from "../../src/graphql/queries";
import type { CorpusType } from "../../src/types/graphql-api";
import { buildMentionSearchMocks } from "../utils/mentionSearchMocks";
import { createMockThread } from "./utils/mockThreadData";

// Component imports — kept in standalone statements so Playwright CT's
// babel rewrite recognises them as JSX components (CLAUDE.md pitfall #16).
import { MemoryRouter } from "react-router-dom";
import { MockedProvider } from "@apollo/client/testing";
import { Provider as JotaiProvider } from "jotai";
import { SidebarLayoutHarness } from "./ThreadDetailSidebarLayoutHarness";

/**
 * What a pick from the @ menu writes into a reply. The thread is opened from
 * "corpus-1" (see the harness), which holds the document that is picked.
 */
const matter = {
  id: "corpus-1",
  slug: "acme-v-beta",
  title: "Acme v. Beta",
  creator: { id: "user-2", slug: "partner" },
};
const lease = {
  id: "doc-2",
  slug: "lease",
  title: "Lease",
  creator: { id: "user-1", slug: "associate" },
  linkCorpus: matter as typeof matter | null,
};

test.describe("Mentioning a document in a reply", () => {
  for (const { where, corpus, picked, entry, href } of [
    {
      where: "in a thread without a corpus, the corpus stays unnamed",
      corpus: null,
      picked: lease,
      // The menu itself says where the document is: whoever picks may know.
      entry: 'in "Acme v. Beta" by @associate',
      href: "/d/associate/lease",
    },
    {
      where: "in a thread of the corpus, the link goes through it",
      corpus: createMockThread().chatWithCorpus as CorpusType,
      picked: lease,
      entry: 'in "Acme v. Beta" by @associate',
      href: "/d/partner/acme-v-beta/lease?creator=associate",
    },
    {
      where: "unless the server names no corpus that leads to the document",
      corpus: createMockThread().chatWithCorpus as CorpusType,
      picked: { ...lease, linkCorpus: null },
      entry: "by @associate",
      href: "/d/associate/lease",
    },
  ]) {
    test(where, async ({ mount, page }) => {
      const thread = createMockThread({ chatWithCorpus: corpus });
      await mount(
        <MemoryRouter initialEntries={["/?thread=thread-1"]}>
          <MockedProvider
            mocks={[
              {
                request: {
                  query: GET_THREAD_DETAIL,
                  variables: { conversationId: "thread-1" },
                },
                result: { data: { conversation: thread } },
              },
              ...buildMentionSearchMocks("Lease", corpus?.id, [], [picked]),
            ]}
            addTypename={false}
          >
            <JotaiProvider>
              <SidebarLayoutHarness />
            </JotaiProvider>
          </MockedProvider>
        </MemoryRouter>
      );

      const editor = page.locator(".ProseMirror");
      await editor.click();
      await page.keyboard.type("See @Lease");
      await page.getByText(entry, { exact: true }).click();

      const link = editor.locator("a");
      await expect(link).toHaveText("Lease");
      await expect(link).toHaveAttribute("href", href);
      await expect(editor).toHaveText("See Lease ");
    });
  }
});
