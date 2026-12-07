"""v1 reconciliation constants, copied without collector startup imports."""
TABLE_KEYS = {
    "ohlcv": ["symbol", "ts", "exchange"],
    "funding": ["symbol", "ts", "exchange"],
    "open_interest": ["symbol", "ts", "exchange"],
    "liquidations": ["symbol", "ts", "interval"],
    "options_dvol": ["currency", "ts"],
    "options_chain": ["instrument", "ts"],
}


# Funding rows carry a `kind`: "settled" (a venue's settlement history) or
# "live" (the current rate sampled at the run hour). Both can land on the same
# key at a settlement hour; the settled value wins. Legacy rows have no kind.
KIND_RANK = {"live": 0, "settled": 2}
UNKNOWN_KIND_RANK = 1


