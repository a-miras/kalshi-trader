"""Execution (WP1.6): turns approved intents into orders and tracks them to the end.

* :mod:`execution.orders` holds the shared types and the order state machine.
* :mod:`execution.paper` simulates fills against the live book. Pure, no I/O.
* :mod:`execution.kalshi` places real orders through the Kalshi client.
* :mod:`execution.manager` decides what to place and cancel, and saves the results.
* :mod:`execution.service` connects the manager to the event bus.

One approved intent leads to at most one order, whatever is repeated or lost.
"""
