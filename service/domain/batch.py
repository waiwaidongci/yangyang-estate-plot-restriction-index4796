"""Alias module for the offline batch handoff domain.

The canonical implementation lives in :mod:`service.domain.handoff`; this
module keeps the ``batch`` entry point name available for callers that think
of the feature as batch ingestion.
"""
from .handoff import (
    MAX_ITEMS,
    RECHECK_VERDICTS,
    build_manifest,
    classify,
    complete,
    complete_recheck,
    item_dto,
    list_batches,
    read,
    read_manifest,
    recheck_queue,
    setup,
    submit,
    submit_batch,
)

__all__ = [
    'MAX_ITEMS', 'RECHECK_VERDICTS', 'build_manifest', 'classify', 'complete',
    'complete_recheck', 'item_dto', 'list_batches', 'read', 'read_manifest',
    'recheck_queue', 'setup', 'submit', 'submit_batch',
]
