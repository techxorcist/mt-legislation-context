"""Test-suite-wide environment guards."""

import os

# get_bill_text resolves fresh PDF links for text-less documents via a live
# docs-service call; tests must never hit the network. Tests that exercise
# the link itself monkeypatch queries._resolve_pdf_url directly.
os.environ.setdefault("MT_LEG_DISABLE_PDF_LINKS", "1")

# The Refresher's default is to download the prebuilt DB artifact from the
# GitHub Release; tests must never reach for it. The suite runs the local
# build path, and the artifact tests opt in with an explicit file:// base.
os.environ.setdefault("MT_LEG_DB_SOURCE", "build")
