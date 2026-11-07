"""Service layer for the ``works`` app (ingestion / extraction / upload).

This package module is intentionally import-light: importing
``works.services.extraction`` must work without Django being configured, so
standalone scripts (matching, QA, demo tooling) can reuse the extractor.
"""
