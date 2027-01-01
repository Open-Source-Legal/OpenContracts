import React from "react";
import { test, expect } from "./utils/coverage";
import { SignedOutVisitorHarness } from "./CookieConsentPromptTestWrapper";

const SCREENS = [
  { name: "desktop", width: 1280, height: 800 },
  { name: "mobile", width: 390, height: 844 },
];

for (const { name, width, height } of SCREENS) {
  test(`a signed-out visitor can sign in instead of accepting (${name})`, async ({
    mount,
    page,
  }) => {
    await page.setViewportSize({ width, height });
    await mount(<SignedOutVisitorHarness />);

    const accept = page.getByRole("button", { name: "Accept and continue" });
    const signIn = page.getByRole("button", { name: "Sign in" });
    await expect(accept).toBeInViewport({ ratio: 1 });
    await expect(signIn).toBeInViewport({ ratio: 1 });

    await signIn.click();
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await page.getByLabel("Username").fill("pat");
  });
}
