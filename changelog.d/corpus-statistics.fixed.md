- `communityStats(corpusId:)` and `leaderboard(metric: ANNOTATIONS, corpusId:)` returned an
  error for every corpus: both filtered on `document__corpus__id`, which is no lookup.
  They now count the rows of `AnnotationService.get_corpus_annotations`, so the numbers
  are those of the annotations that the viewer can list in that corpus
  (`config/graphql/social_queries.py::_visible_annotations`).
