"""Standalone OpenContracts structured data extraction.

Run a fieldset's columns over documents served by any OpenContracts-
compatible API and get one JSONL file per column::

    import asyncio
    from oc_extract import (
        DocumentSelection, EngineConfig, OpenContractsGraphQLSource, run_extraction,
    )

    async def main():
        async with OpenContractsGraphQLSource(
            "https://contracts.example.com", token="..."
        ) as source:
            result = await run_extraction(
                source,
                fieldset_id="12",
                selection=DocumentSelection(corpus_id="4"),
                output_dir="out",
                config=EngineConfig(model="anthropic:claude-sonnet-5-5"),
            )
        print(result.files)

    asyncio.run(main())
"""

__version__ = "0.1.0"

from oc_extract.engine import (  # noqa: E402
    DocumentContext,
    EngineConfig,
    extract_column,
)
from oc_extract.index import DocumentIndex  # noqa: E402
from oc_extract.models import (  # noqa: E402
    Annotation,
    Column,
    Document,
    ExtractionRecord,
    ExtractionStatus,
    Fieldset,
)
from oc_extract.runner import (  # noqa: E402
    ConfigurationError,
    RunResult,
    run_extraction,
)
from oc_extract.sources import (  # noqa: E402
    BundleSource,
    DocumentSelection,
    DocumentSource,
    NotFoundError,
    OpenContractsGraphQLSource,
    SourceError,
)

__all__ = [
    "Annotation",
    "BundleSource",
    "Column",
    "ConfigurationError",
    "Document",
    "DocumentContext",
    "DocumentIndex",
    "DocumentSelection",
    "DocumentSource",
    "EngineConfig",
    "ExtractionRecord",
    "ExtractionStatus",
    "Fieldset",
    "NotFoundError",
    "OpenContractsGraphQLSource",
    "RunResult",
    "SourceError",
    "__version__",
    "extract_column",
    "run_extraction",
]
