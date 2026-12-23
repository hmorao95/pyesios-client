"""
This module is a quickstart for pyesios.

Set your token first (never hard-code it):

    export ESIOS_TOKEN=xxxxxxxx        # macOS / Linux
    set ESIOS_TOKEN=xxxxxxxx           # Windows (session only)

Request a free token from consultasios@ree.es.
"""

from __future__ import annotations  # For postponed evaluation of annotations

from pyesios import EsiosClient  # For the client the quickstart calls

client = EsiosClient()  # token read from ESIOS_TOKEN

# 1) Find indicator ids by name.
print(client.search("restricciones")[["id", "name"]].head())

# 2) Day-ahead technical-restriction cost component (EUR/MWh), monthly
#    averages (without time_agg ESIOS documents a sum).
cost = client.indicator(
    884,
    start="2021-01-01",
    end="2025-12-31",
    time_trunc="month",
    time_agg="average",
)
print(cost[["datetime", "value"]].head())

# 3) The "gas gap": combined-cycle base programme (PBF, id 9) minus the
#    post-redispatch viable programme (PVP, id 44), daily.
pbf = client.indicator(9, start="2024-01-01", end="2024-12-31", time_trunc="day")
pvp = client.indicator(44, start="2024-01-01", end="2024-12-31", time_trunc="day")
print("PBF days:", len(pbf), " PVP days:", len(pvp))
