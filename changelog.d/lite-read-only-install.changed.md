- **The lite run profile no longer needs Poppler and can run from a read-only
  installation.**
  - Thumbnails, redaction, page images for agents and the FUNSD export draw pages
    with PDFium (`opencontractserver/lite/pdf_rendering.py`), which installs with
    pip on every platform. Without Poppler they failed, and Macs and Windows PCs do
    not have it. The standard stack still uses Poppler.
  - Authority packs default to the data directory instead of the checkout and
    `/tmp` (`config/settings/lite.py`), and `run_lite` works in that directory, so
    the FUNSD export writes its page images there. In the lite container, whose
    code belongs to another user, that export could not write them.
  - File types come from Python's own table (`opencontractserver/lite/file_types.py`),
    not from the Windows registry, where any program may have changed them. With a
    wrong type for `.mjs`, browsers showed no PDF.
