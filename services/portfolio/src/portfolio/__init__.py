"""Portfolio service (WP1.7): positions, profit and loss, settlements, reconciliation.

* :mod:`portfolio.ledger` is the pure core: fills and results in, exact money out.
* :mod:`portfolio.checks` compares two sets of records, also without I/O.
* :mod:`portfolio.store` reads fills and writes positions, settlements and ``pnl_daily``.
* :mod:`portfolio.tracker` ties them together and decides when figures can be trusted.
* :mod:`portfolio.service` runs the tracker on the event bus.

It never places an order. If its figures fail their checks it stops updating the
account value, and the risk engine then rejects buys.
"""
