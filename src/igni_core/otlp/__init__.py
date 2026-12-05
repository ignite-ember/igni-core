"""Exporting over OTLP to the customer's collector: what every igni process shares.

Kept apart from ``core/observability`` and free of igni's settings, so the
decisions service, which reads no settings, imports it without the rest of
igni: the collector's address (``endpoint.py``), the hand-off of a
backend's collector to the processes it starts (``handoff.py``), the
exporters (``sinks.py``), the resource (``resource.py``), and the log
bridge with its redaction (``log_handler.py``, ``text_redactor.py``).
"""
