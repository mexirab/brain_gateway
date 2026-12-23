"""
ups — UPS power chain visibility.

Every UPS is USB-attached to Jupiter (since 2026-12-23; Helios before): host
NUT feeds the nut-exporter container (monitoring compose, profile `ups`) on
Jupiter:9199, which Prometheus scrapes per UPS (relabel turns each static
target, one per NUT_UPS_NAMES entry, into the `?ups=<name>` URL param the
multi-target exporter requires).

Metric prefix: `network_ups_tools_*`. Labels: `job="nut"`, `node="jupiter"`,
`ups=<ups.conf name>`.

This deployment:
  apc        — APC Back-UPS XS 1500M, feeds Jupiter + Saturn. Full data:
               load %, input voltage, battery voltage (~2670 s runtime at 15%).
  goldenmate — Goldenmate 2000VA LiFePO4 (BMS "Smart-Battery" USB chip):
               status flags, battery charge and runtime only (~240 s).
Panels for data only one UPS reports (load, mains) show that UPS alone.

Status flags (`ups_status{flag=...}`):
  OL = on-line, OB = on battery, LB = low battery, CHRG = charging,
  DISCHRG = discharging, RB = replace battery, OVER = overload.
"""

from __future__ import annotations

from ..dashboard import dashboard
from ..layout import assign_ids, grid_row, row_divider
from ..panels import bargauge, stat, timeseries


def build() -> dict:
    panels: list[dict] = []
    y = 0

    # ------------------------------------------------------------- Overview
    r, y = row_divider("Overview", y)
    panels.append(r)

    overview_row = [
        stat(
            "UPSes off line power",
            # Every scraped UPS (up counts failed scrapes too) minus those
            # reporting OL, so a lost exporter or USB link counts as well; a
            # fixed "1 = green" broke once there were two UPSes. `or vector(0)`:
            # count() of nothing is "No data", not 0.
            '(count(up{job="nut"}) or vector(0)) - (count(network_ups_tools_ups_status{flag="OL"} == 1) or vector(0))',
            unit="none",
            graph_mode="none",
            thresholds=[(None, "green"), (1, "red")],
        ),
        stat(
            "On Battery (now)",
            'count(network_ups_tools_ups_status{flag="OB"} == 1) or vector(0)',
            unit="none",
            graph_mode="none",
            thresholds=[(None, "green"), (1, "red")],
            mappings=[
                {"type": "value", "options": {"0": {"text": "No", "color": "green"}}},
            ],
        ),
        stat(
            "Lowest battery %",
            "min(network_ups_tools_battery_charge)",
            unit="percent",
            graph_mode="area",
            thresholds=[(None, "red"), (20, "yellow"), (50, "green")],
        ),
        stat(
            "Runtime remaining",
            # One value per UPS, not min(): the Goldenmate's flat ~240 s
            # (2026-12-23) would hide the APC's, the one Jupiter runs on.
            "network_ups_tools_battery_runtime",
            unit="s",
            graph_mode="area",
            legend="{{ups}}",
            thresholds=[(None, "red"), (180, "yellow"), (300, "green")],
        ),
    ]
    row, y = grid_row(overview_row, y, heights=[5, 5, 5, 5])
    panels.extend(row)

    # ------------------------------------------------------------- Battery
    r, y = row_divider("Battery State", y)
    panels.append(r)

    battery_row = [
        timeseries(
            "Battery charge %",
            [
                ("network_ups_tools_battery_charge", "{{ups}}"),
            ],
            unit="percent",
            min_value=0,
            max_value=100,
            thresholds=[(None, "red"), (20, "yellow"), (50, "green")],
            description="battery.charge percent.",
        ),
        timeseries(
            "Battery runtime remaining",
            [
                ("network_ups_tools_battery_runtime", "{{ups}}"),
            ],
            unit="s",
            thresholds=[(None, "red"), (180, "yellow"), (300, "green")],
            description="Seconds at current load, as the UPS estimates it. Drops fast on grid loss.",
        ),
    ]
    row, y = grid_row(battery_row, y, heights=[8, 8])
    panels.extend(row)

    # ------------------------------------------------------------- Load & mains
    # Only UPSes that publish ups.load / input.voltage draw a line here (the APC
    # does, the Goldenmate doesn't).
    r, y = row_divider("Load & Mains", y)
    panels.append(r)

    load_row = [
        timeseries(
            "UPS load %",
            [
                ("network_ups_tools_ups_load", "{{ups}}"),
            ],
            unit="percent",
            min_value=0,
            max_value=100,
            thresholds=[(None, "green"), (70, "yellow"), (90, "red")],
            description="ups.load: percent of the UPS's rated output. Over 90% for 2 min fires UPSOverload.",
        ),
        timeseries(
            "Estimated output (W)",
            [
                ("network_ups_tools_ups_load / 100 * network_ups_tools_ups_realpower_nominal", "{{ups}}"),
            ],
            unit="watt",
            min_value=0,
            description=(
                "ups.load × ups.realpower.nominal (the APC: 900 W). A GPU burst shorter than "
                "UPSOverload's 2 min shows here and nowhere else."
            ),
        ),
        timeseries(
            "Mains input voltage",
            [
                ("network_ups_tools_input_voltage", "{{ups}}"),
            ],
            unit="volt",
            description=(
                "input.voltage. The UPS switches to battery by itself outside its transfer "
                "points (the APC: below 88 V or above 139 V), and UPSOnBattery pages then."
            ),
        ),
    ]
    row, y = grid_row(load_row, y, heights=[8, 8, 8])
    panels.extend(row)

    # ------------------------------------------------------------- Status flags
    r, y = row_divider("Status Flags", y)
    panels.append(r)

    # NUT exposes a 1/0 series per flag per UPS. We surface the meaningful
    # ones as bargauges (anything > 0 is unusual or actionable).
    status_row = [
        bargauge(
            "Active status flags (per UPS)",
            # Sum each UPS's set flags. OL is normal so we exclude it from
            # the alert-attention view; everything else trending non-zero
            # is worth a glance.
            'sum by (ups) (network_ups_tools_ups_status{flag!~"OL"})',
            unit="none",
            thresholds=[(None, "green"), (1, "yellow"), (2, "red")],
        ),
        bargauge(
            "On Battery flag",
            'network_ups_tools_ups_status{flag="OB"}',
            unit="none",
            thresholds=[(None, "green"), (1, "red")],
        ),
        bargauge(
            "Low Battery flag",
            'network_ups_tools_ups_status{flag="LB"}',
            unit="none",
            thresholds=[(None, "green"), (1, "red")],
        ),
        bargauge(
            "Replace Battery flag",
            'network_ups_tools_ups_status{flag="RB"}',
            unit="none",
            thresholds=[(None, "green"), (1, "red")],
        ),
    ]
    row, y = grid_row(status_row, y, heights=[6, 6, 6, 6])
    panels.extend(row)

    # ------------------------------------------------------------- Exporter health
    r, y = row_divider("Exporter Health", y)
    panels.append(r)

    health_row = [
        timeseries(
            "Scrape success",
            [
                ('up{job="nut"}', "{{ups}}"),
            ],
            unit="none",
            min_value=0,
            max_value=1,
            thresholds=[(None, "red"), (1, "green")],
            description="0 = exporter unreachable or NUT server down. Sub-15s gaps are normal.",
        ),
        timeseries(
            "Scrape duration",
            [
                ('scrape_duration_seconds{job="nut"}', "{{ups}}"),
            ],
            unit="s",
            description="Time for Prometheus to fetch /ups_metrics?ups=<name> from the exporter.",
        ),
    ]
    row, y = grid_row(health_row, y, heights=[8, 8])
    panels.extend(row)

    return dashboard(
        title="UPS / Power Chain",
        uid="ups-power-chain",
        description=(
            "Every UPS USB-attached to Jupiter (here: APC Back-UPS XS 1500M for Jupiter + Saturn, "
            "Goldenmate 2000VA LiFePO4). Source: druggeri/nut_exporter via NUT on the Jupiter host."
        ),
        tags=["brain-gateway", "infra", "ups"],
        panels=assign_ids(panels),
        time_from="now-6h",
    )
