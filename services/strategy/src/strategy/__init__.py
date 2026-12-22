"""Strategy service (WP1.4): decides when a trade is worth its price and fee.

* :mod:`strategy.fees` is Kalshi's fee model.
* :mod:`strategy.fair_value` is the first strategy. It is pure: no I/O, no clock.
* :mod:`strategy.runner` decides when a strategy may act, and saves and publishes
  what it decides.
* :mod:`strategy.store` and :mod:`strategy.service` connect it to Postgres and Redis.

It only asks. The risk engine approves, and the execution service places orders.
"""
