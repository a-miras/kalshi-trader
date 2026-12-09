"""Signal providers (WP1.2): fetch outside data on a schedule and store it raw.

The first provider family is the National Weather Service (``api.weather.gov``):
gridpoint forecasts, hourly forecasts and station observations. Every fetch is
stored in ``raw_signals`` with the time it was fetched and the period it
describes, and published as ``signal.raw`` on ``sig.raw``.
"""
