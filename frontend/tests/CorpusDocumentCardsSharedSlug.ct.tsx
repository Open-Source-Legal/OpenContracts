/**
 * Two people each added an "NDA" to one corpus, and both got the same slug. A click in
 * the document list opens the one that was clicked.
 */
import { test, expect } from "./utils/coverage";
import { CorpusDocumentCardsArticleTestWrapper } from "./CorpusDocumentCardsArticleTestWrapper";

test.describe("CorpusDocumentCards - documents that share a slug", () => {
  for (const creator of ["owner", "bob"]) {
    test(`opens the one that ${creator} added`, async ({ mount, page }) => {
      await mount(
        <CorpusDocumentCardsArticleTestWrapper
          hasArticle={false}
          cards={["bob", "owner"].map((name) => ({
            id: `doc-${name}`,
            slug: "nda-2",
            title: `NDA from ${name}`,
            creator: name,
          }))}
        />
      );
      await page.getByText(`NDA from ${creator}`).first().click();
      await expect(page.getByTestId("location")).toHaveText(
        `/d/owner/leases/nda-2?creator=${creator}`
      );
    });
  }
});
