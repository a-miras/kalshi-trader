"""Risk engine (WP1.5): approves, shrinks or rejects trade intents.

* :mod:`risk.rules` is the pure core: every limit and the sizing, no I/O.
* :mod:`risk.store` loads the state the rules need and records verdicts.
* :mod:`risk.service` connects both to the event bus and runs the kill switch.

It fails closed: anything missing, stale or broken means "no".
"""
