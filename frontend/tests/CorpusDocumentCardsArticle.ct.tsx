/**
 * The article of a corpus among its documents. It is told apart by what the
 * server says, not by its title.
 */
import { test, expect } from "./utils/coverage";
import { CorpusDocumentCardsArticleTestWrapper } from "./CorpusDocumentCardsArticleTestWrapper";

test.describe("CorpusDocumentCards - article", () => {
  test("opens the article in its editor", async ({ mount, page }) => {
    await mount(<CorpusDocumentCardsArticleTestWrapper />);
    await expect(page.getByText("Readme.CAML")).toHaveCount(2);
    await page.getByText("Readme.CAML").nth(1).click();
    await expect(page.getByText("Article editor opened")).toBeVisible();
    await expect(page.getByTestId("location")).toHaveText("/c/owner/leases");
  });

  test("opens a document with the same title in the viewer", async ({
    mount,
    page,
  }) => {
    await mount(<CorpusDocumentCardsArticleTestWrapper />);
    await expect(page.getByText("Readme.CAML")).toHaveCount(2);
    await page.getByText("Readme.CAML").first().click();
    await expect(page.getByTestId("location")).toHaveText(
      "/d/owner/leases/other-matter"
    );
    await expect(page.getByText("Article editor opened")).toHaveCount(0);
  });

  test("opens the document that was clicked, whoever else has its slug", async ({
    mount,
    page,
  }) => {
    await mount(
      <CorpusDocumentCardsArticleTestWrapper hasArticle={false} sameSlug />
    );
    for (const [title, creator] of [
      ["NDA of a member", "member"],
      ["NDA of the owner", "owner"],
    ]) {
      await page.getByText(title).click();
      await expect(page.getByTestId("location")).toHaveText(
        "/d/owner/leases/nda"
      );
      await expect(page.getByTestId("query")).toHaveText(`?by=${creator}`);
    }
  });

  test("offers to create an article beside such a document", async ({
    mount,
    page,
  }) => {
    await mount(<CorpusDocumentCardsArticleTestWrapper hasArticle={false} />);
    await expect(page.getByTestId("create-article-placeholder")).toBeVisible();
  });
});
