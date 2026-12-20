- `AgentAPI.get_structured_response_and_sources_from_document`
  (`opencontractserver/llms/api.py`) and the `opencontractserver/utils/text_alignment.py`
  re-export, both without callers once fieldset cells moved to Tabula Razer.
  Import alignment from `oc_extract.grounding`. `constants/extraction.py`
  now keeps only the names the server uses.
