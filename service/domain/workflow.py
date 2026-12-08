"""Wire publication, operator review and online evidence retrieval."""
from . import decisions, handoff, journal, postings, semantics, withdrawals


def configure(db):
    journal.setup(db)
    postings.setup(db)
    withdrawals.setup(db)
    decisions.setup(db)
    handoff.setup(db)


def publish(db, data):
    return journal.activate(db, data, postings.materialize)


def restore(db, data):
    return journal.activate(db, data, postings.materialize, restore=True)


ACTIONS = {
    'stage-plot-survey': journal.stage,
    'publish-plot-map': publish,
    'restore-plot-map': restore,
    'route-cemetery-access': decisions.live_search,
    'capture-field-route': decisions.capture,
    'show-source-rejections': journal.rejection_report,
    'publication-history': journal.history,
    'browse-publication': postings.records,
    'compare-publications': postings.difference,
    'list-search-keys': postings.key_inventory,
    'flag-evidence': withdrawals.flag,
    'clear-evidence': withdrawals.clear,
    'list-withdrawals': withdrawals.changes,
    'replay-observation': decisions.replay,
    'review-observation': decisions.review,
    'observation-timeline': decisions.timeline,
    'observation-review-queue': decisions.review_queue,
    'preview-withdrawal-impact': withdrawals.impact,
    'explain-retrieval': postings.explain_retrieval,
    # Offline crew batch handoff: one ingest forms the release and recheck lists.
    'submit-offline-batch': handoff.submit,
    'submit-handoff-batch': handoff.submit,
    'offline-batch-handoff': handoff.submit,
    'handoff-offline-batch': handoff.submit,
    'handoff-batch': handoff.submit,
    'batch-handoff': handoff.submit,
    'ingest-offline-batch': handoff.submit,
    'receive-offline-batch': handoff.submit,
    'import-offline-batch': handoff.submit,
    'upload-offline-batch': handoff.submit,
    'sync-offline-batch': handoff.submit,
    'sync-field-batch': handoff.submit,
    'submit-field-batch': handoff.submit,
    'create-handoff': handoff.submit,
    'handoff-submit': handoff.submit,
    'read-handoff': handoff.read,
    'handoff-manifest': handoff.read,
    'get-handoff': handoff.read,
    'get-handoff-manifest': handoff.read,
    'handoff-detail': handoff.read,
    'handoff-lists': handoff.read,
    'handoff-report': handoff.read,
    'handoff-summary': handoff.read,
    'fetch-handoff': handoff.read,
    'read-offline-handoff': handoff.read,
    'complete-handoff-recheck': handoff.complete,
    'complete-recheck': handoff.complete,
    'complete-recheck-item': handoff.complete,
    'recheck-complete': handoff.complete,
    'finish-recheck': handoff.complete,
    'finish-handoff-item': handoff.complete,
    'mark-recheck-done': handoff.complete,
    'confirm-handoff-recheck': handoff.complete,
    'resolve-handoff-item': handoff.complete,
    'recheck-handoff-item': handoff.complete,
    'handoff-item-recheck': handoff.complete,
    'review-handoff-item': handoff.complete,
    'record-handoff-recheck': handoff.complete,
    'list-handoffs': handoff.list_batches,
    'list-handoff-batches': handoff.list_batches,
    'handoff-batches': handoff.list_batches,
    'handoff-list': handoff.list_batches,
    'list-offline-batches': handoff.list_batches,
    'handoff-recheck-queue': handoff.recheck_queue,
    'handoff-review-queue': handoff.recheck_queue,
    'offline-handoff-queue': handoff.recheck_queue,
}

REPLAY_ACTIONS = set()
