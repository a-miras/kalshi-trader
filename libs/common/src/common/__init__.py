"""Shared building blocks used by every service.

Modules:
    money: exact Money, Price and Probability types (no floats).
    config: settings and risk limits loaded from the environment.
    logs: structured JSON logging with correlation ids.
    enums: shared enumerations (mode, side, stream names, ...).
    events: event envelope and payload schemas for Redis Streams.
    domain: non-event domain types used by plugins.
    protocols: SignalProvider, Model and Strategy plugin interfaces.
    schema_export: JSON Schema export of the event contracts.
"""

__version__ = "0.1.0"
