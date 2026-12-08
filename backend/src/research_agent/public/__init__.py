"""Stable CoRAgent Python interfaces for installed controller-side plugins (API version 1)."""

API_VERSION = 1

__all__ = ("API_VERSION", "record_delivery_evidence")


def record_delivery_evidence(root, receipt, *, title="External delivery", receipt_ref=None, identity=None):
    """Journal an external delivery fact idempotently; returns a pending projection error, never resends."""
    from research_agent.application.delivery_evidence import record_delivery_evidence as record
    return record(root, receipt, title=title, receipt_ref=receipt_ref, identity=identity)
