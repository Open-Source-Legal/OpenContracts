- **`RelationshipType.sourceAnnotationIds` / `targetAnnotationIds` (#2609).**
  These are unpaged lists of the global IDs of a relationship's readable
  endpoints (`config/graphql/annotation_types.py::_readable_endpoint_ids`).
  They return the rows of the `sourceAnnotations` / `targetAnnotations`
  connections, through the same `AnnotationType` visibility hook. Those
  connections are capped at `RELAY_CONNECTION_MAX_LIMIT` per page, so clients
  such as Tabula Razer had to page each relationship through `relationship(id:)`;
  one field now returns every endpoint.
