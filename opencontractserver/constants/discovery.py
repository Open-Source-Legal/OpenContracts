"""Constants for the discovery module (robots.txt, llms.txt, sitemap, etc.)."""

# Cache discovery responses for 5 minutes to avoid repeated DB hits
DISCOVERY_CACHE_SECONDS = 300

# Upper bound on the number of public corpuses returned by discovery endpoints
# to prevent memory issues with very large public corpus sets.
MAX_PUBLIC_CORPUSES = 500

# Maximum number of results the public search API will return per request.
MAX_SEARCH_RESULTS = 50

# How many corpuses an "ambiguous slug" error names. Anyone can publish a corpus
# under an existing slug, so the list needs a limit.
MAX_AMBIGUOUS_CORPUSES_LISTED = 10

# The same for the documents of one corpus. Anyone who may write to it can add one.
MAX_AMBIGUOUS_DOCUMENTS_LISTED = 10
