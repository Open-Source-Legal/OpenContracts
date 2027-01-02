import { describe, expect, it } from "vitest";
import type { UnifiedMentionResource } from "../../components/threads/hooks/useUnifiedMentionSearch";
import type { MentionedResourceType } from "../../types/graphql-api";
import {
  buildMentionLink,
  findMentionedResource,
  mentionDestination,
} from "../mentionLink";

const acme = {
  id: "corpus-acme",
  slug: "acme-v-beta",
  title: "Acme v. Beta",
  creator: { slug: "partner" },
};
const lease = { slug: "lease", creator: { slug: "associate" } };

const picked = {
  document: {
    id: "doc-1",
    type: "document",
    title: "Lease",
    document: { ...lease, corpus: acme },
  },
  annotation: {
    id: "ann-1",
    type: "annotation",
    title: "Rent is due",
    annotation: {
      rawText: "Rent is due",
      page: 1,
      label: { text: "Clause", color: "#000" },
      document: { id: "doc-1", title: "Lease", ...lease },
      corpus: acme,
    },
  },
  agent: {
    id: "agent-1",
    type: "agent",
    title: "Helper",
    agent: {
      id: "agent-1",
      name: "Helper",
      slug: "helper",
      description: "",
      scope: "CORPUS",
      mentionFormat: "@agent:helper",
      corpus: acme,
    },
  },
} satisfies Record<string, UnifiedMentionResource>;

describe("buildMentionLink", () => {
  it.each([
    ["document", "Lease", "/d/associate/lease"],
    [
      "annotation",
      '"Rent is due" (Clause)',
      "/d/associate/lease?ann=ann-1&structural=true",
    ],
    ["agent", "@agent:helper", "/agents/helper"],
  ] as const)(
    "does not say which corpus a %s is in to readers from elsewhere",
    (kind, label, href) => {
      for (const corpusId of [undefined, "corpus-other"]) {
        expect(buildMentionLink(picked[kind], corpusId)).toEqual({
          label,
          href,
        });
      }
    }
  );

  it.each([
    ["document", "Lease", "/d/partner/acme-v-beta/lease?by=associate"],
    [
      "annotation",
      '"Rent is due" (Clause)',
      "/d/partner/acme-v-beta/lease?by=associate&ann=ann-1&structural=true",
    ],
    ["agent", "@agent:helper", "/c/corpus-acme/acme-v-beta/agents/helper"],
  ] as const)(
    "links to a %s inside the corpus of the conversation",
    (kind, label, href) => {
      expect(buildMentionLink(picked[kind], acme.id)).toEqual({ label, href });
    }
  );

  it("links to what belongs to no corpus", () => {
    const { document, annotation, agent } = picked;
    const loose: [UnifiedMentionResource, string][] = [
      [
        { ...document, document: { ...lease, corpus: undefined } },
        "/d/associate/lease",
      ],
      [
        {
          ...annotation,
          annotation: { ...annotation.annotation, corpus: null },
        },
        "/d/associate/lease?ann=ann-1&structural=true",
      ],
      [
        { ...agent, agent: { ...agent.agent, scope: "GLOBAL", corpus: null } },
        "/agents/helper",
      ],
    ];
    for (const [resource, href] of loose) {
      expect(buildMentionLink(resource, acme.id).href).toBe(href);
    }
  });

  it("names a corpus that was picked itself", () => {
    expect(
      buildMentionLink({
        id: acme.id,
        type: "corpus",
        title: acme.title,
        corpus: acme,
      })
    ).toEqual({ label: "Acme v. Beta", href: "/c/partner/acme-v-beta" });
  });

  it("links to a person by slug, or by ID without one", () => {
    const person = (slug: string | null): UnifiedMentionResource => ({
      id: "user-1",
      type: "user",
      title: "ann",
      user: { id: "user-1", slug },
    });
    expect(buildMentionLink(person("ann"))).toEqual({
      label: "@ann",
      href: "/users/ann",
    });
    expect(buildMentionLink(person(null)).href).toBe("/users/user-1");
  });

  it("shortens a long annotation and falls back to its label", () => {
    const quote = (rawText: string | null) =>
      buildMentionLink({
        ...picked.annotation,
        annotation: { ...picked.annotation.annotation, rawText },
      }).label;
    expect(quote("a".repeat(500))).toMatch(/^"a+…" \(Clause\)$/);
    expect(quote("a".repeat(500)).length).toBeLessThan(100);
    expect(quote(null)).toBe("[Clause] (Clause)");
  });

  it("gives an agent without a mention format the usual one", () => {
    const { agent } = picked;
    expect(
      buildMentionLink({
        ...agent,
        agent: { ...agent.agent, mentionFormat: null },
      }).label
    ).toBe("@agent:helper");
  });
});

describe("the way a mention leads", () => {
  const inCorpus = "/d/partner/acme-v-beta/lease";
  const annotated = "/d/associate/lease?ann=7&structural=true";
  const document: MentionedResourceType = {
    id: "1",
    type: "document",
    slug: "lease",
    title: "Lease",
    url: inCorpus,
    link: "/d/associate/lease",
  };
  const annotation: MentionedResourceType = {
    id: "7",
    type: "annotation",
    title: "Clause",
    url: annotated,
    link: annotated,
    document: { id: "1", slug: "lease", title: "Lease", url: inCorpus },
  };
  const follow = (href: string, resources: MentionedResourceType[]) =>
    mentionDestination(href, findMentionedResource(href, resources));

  it("goes through the corpus that the server names to this reader", () => {
    const resources = [annotation, document, { ...document, link: inCorpus }];
    expect(follow("/d/associate/lease", resources)).toBe(inCorpus);
    expect(follow(inCorpus, resources)).toBe(inCorpus);
    expect(follow(annotated, resources)).toBe(
      `${inCorpus}?ann=7&structural=true`
    );
  });

  it("keeps the version and the thread that the link names", () => {
    for (const rest of ["?v=2", "?thread=5&message=9", "?ann=1,2", "#page-3"]) {
      const href = `/d/associate/lease${rest}`;
      expect(follow(href, [{ ...document, link: href }])).toBe(inCorpus + rest);
    }
  });

  const named = `${inCorpus}?by=associate`;

  it("names the creator of the document where the server does", () => {
    for (const [rest, leadsTo] of [
      ["", named],
      ["?v=2#page-3", `${named}&v=2#page-3`],
    ]) {
      const href = `/d/associate/lease${rest}`;
      expect(follow(href, [{ ...document, url: named, link: href }])).toBe(
        leadsTo
      );
    }
  });

  it("follows a link into a corpus as it is written", () => {
    // The server tells about the current version. For an earlier one, the slug and
    // the creator can name another document.
    for (const href of [
      inCorpus,
      `${inCorpus}?v=1`,
      `${inCorpus}?by=client`,
      `${inCorpus}?by=client&v=1#page-3`,
    ]) {
      expect(follow(href, [{ ...document, url: named, link: href }])).toBe(
        href
      );
    }
  });

  it("leads to the document of an annotation", () => {
    const told: MentionedResourceType = {
      ...annotation,
      document: { id: "1", slug: "lease", title: "Lease", url: named },
    };
    for (const [href, leadsTo] of [
      [`${inCorpus}?ann=7`, `${named}&ann=7`],
      [`${inCorpus}?by=client&v=1&ann=7`, `${inCorpus}?by=client&v=1&ann=7`],
    ]) {
      expect(follow(href, [{ ...told, link: href }])).toBe(leadsTo);
    }
  });

  it("keeps two documents with the same slug apart", () => {
    const other: MentionedResourceType = {
      ...document,
      id: "2",
      url: "/d/client/deals/lease",
      link: "/d/client/lease",
    };
    for (const resources of [
      [document, other],
      [other, document],
    ]) {
      expect(follow("/d/associate/lease", resources)).toBe(inCorpus);
      expect(follow("/d/client/lease", resources)).toBe(other.url);
    }
    // This reader may not open the other one.
    expect(follow("/d/client/lease", [document])).toBe("/d/client/lease");
  });

  it("follows the link as written when the server names nothing", () => {
    const others: MentionedResourceType[] = [
      { ...document, link: "/d/partner/acme-v-beta/other" },
      { ...document, type: "corpus", link: "/c/partner/lease" },
    ];
    for (const href of [
      "/d/associate/lease",
      annotated,
      "/c/partner/lease/agents/helper",
      "/users/ann",
    ]) {
      expect(follow(href, [])).toBe(href);
      expect(follow(href, others)).toBe(href);
    }
  });

  it("keeps an annotation link whose document has no address", () => {
    const { url: _url, ...unaddressed } = annotation.document!;
    expect(follow(annotated, [{ ...annotation, document: unaddressed }])).toBe(
      annotated
    );
  });
});
