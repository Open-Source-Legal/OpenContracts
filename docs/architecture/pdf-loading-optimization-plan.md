# PDF Loading Performance Optimization Plan

> **Status**: Phases 1 and 3a are done. The others are ideas that nobody has started. Since they were
> written, the pages are drawn by `@os-legal/react-contract-annotate`
> ([document viewer](../frontend/document_viewer.md)), so check Phase 4 against that first.

## Problem Statement

A document of 200 pages can have 4,000-6,000 structural annotations (paragraphs, headers, sections).
Each has a `json` field with token positions and its `rawText`, so they make 5-20MB of JSON. The
viewer used to load all of them, with all other annotations and relationships, in the one query that
opens a document (`GET_DOCUMENT_KNOWLEDGE_AND_ANNOTATIONS`). Most readers never saw them, because
structural annotations are hidden until somebody switches them on.

## Optimization Strategy

### Phase 1: Don't Load Structural Annotations by Default (done)

- `GET_DOCUMENT_KNOWLEDGE_AND_ANNOTATIONS` in `frontend/src/graphql/queries.ts` asks for
  `allAnnotations` and `allRelationships` with `isStructural: false`.
- `GET_DOCUMENT_STRUCTURAL_ANNOTATIONS` in the same file loads the structural ones. With
  `annotationIds` it loads only those, which is what a link to a structural annotation needs.
- `frontend/src/components/knowledge_base/document/document_kb/useStructuralAnnotations.ts` decides
  when to send it: once, when the reader switches structural annotations on, or for the
  annotations in the URL.

### Phase 2: Progressive Annotation Loading (Medium Win)

Even non-structural annotations can be numerous (analysis-generated annotations). Load them progressively.

#### 2a. Page-aware annotation fetching

`DocumentType` has `pageAnnotations` and `pageRelationships`, which take a list of pages. The app does
not use them yet. They allow loading by what is in view:

```graphql
query GetPageAnnotations($documentId: ID!, $corpusId: ID!, $pages: [Int]!) {
  document(id: $documentId, corpusId: $corpusId) {
    pageAnnotations(corpusId: $corpusId, pages: $pages, structural: false) {
      id
      page
      rawText
      json
      annotationLabel {
        id
        text
        color
      }
    }
    pageRelationships(corpusId: $corpusId, pages: $pages, structural: false) {
      id
      relationshipLabel {
        id
        text
      }
    }
  }
}
```

**Strategy**:
1. Initial load: Fetch document metadata + annotations for pages 1-5 (first viewport + overscan)
2. As user scrolls, prefetch annotations for pages entering the overscan zone
3. Cache fetched pages in a `Map<pageNumber, Annotation[]>` atom
4. `useVisibleAnnotations` reads from this map instead of the flat array

#### 2b. Annotation index for sidebar

The sidebar annotation list still needs to know about all annotations, for the count badge and the
scrollable list. It needs only their ID, page, label and `structural` flag. `annotations` can be asked
for just those, in pages, as `GET_DOCUMENT_ANNOTATION_INDEX` does for the table of contents. `json` and
`rawText` are then fetched when a page comes into view.

**Implementation files**:
- `frontend/src/graphql/queries.ts` — new queries
- `frontend/src/components/annotator/hooks/useVisibleAnnotations.ts` — read from the pages loaded so far

### Phase 3: Optimize JSON Field Transfer (Medium Win)

The `json` field on annotations is the heaviest single field — it contains token position arrays for every page the annotation spans. For structural annotations (which are typically single-page), this is moderate, but for multi-page span annotations it can be large.

#### 3a. Compact annotation JSON format (done)

`opencontractserver/annotations/compact_json.py` has the format, and
`frontend/src/utils/compactAnnotationJson.ts` reads it.

#### 3b. Defer `json` field loading

Use a separate query to load `json` only for visible pages. The annotation outline (sidebar list) doesn't need `json` at all.

### Phase 4: Optimize Page Resolution (Small Win)

`frontend/src/components/knowledge_base/document/document_kb/useDocumentLoader.ts` gets every page of
the PDF before it shows the first one, with one `getPage()` each.

#### 4a. Lazy page resolution

Only get the pages in view and a few around them. The heights of the others are needed up front to lay
out the document. PAWLs has them: `width` and `height` of a PAWLs page are the dimensions at scale 1.

#### 4b. Defer `createTokenStringSearch`

This function (`frontend/src/components/annotator/utils.ts`) goes through all pages to build a text
search index. It could run in an idle callback or a Web Worker.

### Phase 5: Count Structural Annotations (Small Win)

A count on `DocumentType` would let the switch for structural annotations say how many there are,
without loading them.

## Implementation Priority

| Phase | Effort | Impact | Risk |
|-------|--------|--------|------|
| 2a: Page-aware annotation fetching | 3-5 days | High | Medium |
| 4a: Lazy page resolution | 1-2 days | Medium | Low |
| 4b: Defer text search index | 0.5 day | Medium | Low |
| 2b: Annotation index for sidebar | 2-3 days | Medium | Medium |
| 3b: Deferred JSON | 1-2 days | Medium | Medium |
| 5: Structural annotation count | 0.5 day | Low | Low |

## Measurements

Measure before and after each phase.

Key metrics to track:
1. Time from navigation to `ViewState.LOADED`
2. GraphQL query response time
3. `processAnnotationsData()` execution time
4. Number of annotations in initial payload
5. PDF page resolution time

## Risks and Mitigations

| Risk | Mitigation |
|------|------------|
| Sidebar features need annotations that are not loaded yet | Find everything that reads the annotation atoms before loading less |
| A page is shown before its annotations are there | Keep a loading state for each page |
| Component tests expect all annotations in the first answer | Update their mocks |
