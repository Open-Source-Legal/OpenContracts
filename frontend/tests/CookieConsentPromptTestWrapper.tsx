import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { CookieConsentPrompt } from "../src/components/cookies/CookieConsentPrompt";
import { Login } from "../src/views/Login";
import { authStatusVar } from "../src/graphql/cache";

/** The consent prompt as a signed-out visitor meets it, next to the login page. */
export const SignedOutVisitorHarness: React.FC = () => {
  authStatusVar("ANONYMOUS");
  return (
    <MemoryRouter initialEntries={["/"]}>
      <CookieConsentPrompt />
      <Routes>
        <Route path="/" element={<p>Discover</p>} />
        <Route path="/login" element={<Login />} />
      </Routes>
    </MemoryRouter>
  );
};
