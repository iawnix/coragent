"""Stable CoRAgent Python interfaces for installed plugins (API version 1)."""
API_VERSION = 1


def record_delivery_evidence(root, receipt, *, title="Email delivery", receipt_ref=None, identity=None):
    """Journal a delivery fact; returns a pending projection error, never resends."""
    from research_agent.application.delivery_evidence import record_delivery_evidence as record
    return record(root, receipt, title=title, receipt_ref=receipt_ref, identity=identity)
