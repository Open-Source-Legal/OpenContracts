- `opencontractserver/utils/pdf_token_extraction.py` is now
  `opencontractserver/utils/pawls_images.py`, holding the three functions
  that still had callers (`load_pawls_data`, `get_image_as_base64`,
  `get_image_data_url`), which read a stored PAWLs layer and its images for
  `llms/tools/image_tools.py` and `utils/multimodal_embeddings.py`. Update
  imports from the old path.
