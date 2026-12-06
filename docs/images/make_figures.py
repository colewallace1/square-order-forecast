"""Draw the README figures from the demand forecast.

    python3 docs/images/make_figures.py

Writes a light and a dark SVG for each figure next to this file. The numbers
come from square_order_forecast.demand_forecast, so the pictures stay true to the code.
Standard library only.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))

from square_order_forecast import demand_forecast as model  # noqa: E402

FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"

THEMES = {
    "light": {
        "ink": "#1f2328", "muted": "#59636e", "rule": "#d1d9e0",
        "accent": "#0969da", "rest": "#c8d1da", "soft": "#ddf4ff",
    },
    "dark": {
        "ink": "#f0f6fc", "muted": "#9198a1", "rule": "#3d444d",
        "accent": "#4493f8", "rest": "#3d444d", "soft": "#12263f",
    },
}

# The worked example used across the figures: an item that sells on 40% of
# in-stock days, 1.6 units on a day it sells, with 12 days until the order
# after this one lands (1 day to place + 3 lead + 1 receiving + 7 until the
# next order). 12 days is within 14, so the target is P90.
SALE_CHANCE = 0.40
UNITS_PER_SALE_DAY = 1.6
HORIZON_DAYS = 12
PRIOR_DAYS = 14  # LOCAL_ITEM_PRIOR_DAYS: weight given to what it borrows


def text(x, y, body, *, size=13, fill, anchor="start", weight=400):
    return (f'<text x="{x:.1f}" y="{y:.1f}" font-family="{FONT}" font-size="{size}" '
            f'font-weight="{weight}" fill="{fill}" text-anchor="{anchor}">{body}</text>')


def svg(width, height, parts, title):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
            f'viewBox="0 0 {width} {height}" role="img" aria-label="{title}">'
            f'<title>{title}</title>' + "".join(parts) + "</svg>\n")


def bars(parts, pmf, *, x0, y0, width, height, highlight_to, c, max_units, ymax):
    slot = width / (max_units + 1)
    for units in range(max_units + 1):
        value = pmf[units] if units < len(pmf) else 0.0
        h = height * value / ymax
        fill = c["accent"] if units <= highlight_to else c["rest"]
        parts.append(f'<rect x="{x0 + units * slot + slot * 0.12:.1f}" y="{y0 + height - h:.1f}" '
                     f'width="{slot * 0.76:.1f}" height="{h:.1f}" rx="1.5" fill="{fill}"/>')
    parts.append(f'<line x1="{x0}" y1="{y0 + height}" x2="{x0 + width}" y2="{y0 + height}" '
                 f'stroke="{c["rule"]}"/>')
    step = 1 if max_units <= 8 else 5
    for units in range(0, max_units + 1, step):
        parts.append(text(x0 + units * slot + slot / 2, y0 + height + 17, str(units),
                          size=11, fill=c["muted"], anchor="middle"))
    return slot


def demand_figure(c):
    q = 1.0 / UNITS_PER_SALE_DAY
    day = model.compound_pmf((SALE_CHANCE,), q)
    horizon = model.compound_pmf((SALE_CHANCE,) * HORIZON_DAYS, q)
    level = model.service_percentile_for_horizon(HORIZON_DAYS)
    target = model.pmf_quantile(horizon, level)
    mean = sum(units * p for units, p in enumerate(horizon))

    width, height = 760, 300
    parts = []
    # Left: one day.
    parts.append(text(24, 30, "One day", size=15, weight=600, fill=c["ink"]))
    parts.append(text(24, 50, f"Sells {SALE_CHANCE:.0%} of days, {UNITS_PER_SALE_DAY:g} units when it does",
                      size=12, fill=c["muted"]))
    bars(parts, day, x0=24, y0=76, width=220, height=160, highlight_to=99, c=c,
         max_units=6, ymax=max(day))
    parts.append(text(24 + 220 / 7 / 2, 76 + 160 - day[0] * 160 / max(day) - 8,
                      f"{day[0]:.0%} no sale", size=11, fill=c["muted"]))
    parts.append(text(134, 274, "units sold that day", size=11, fill=c["muted"], anchor="middle"))

    # Arrow between panels.
    parts.append(text(292, 150, f"add up {HORIZON_DAYS} days", size=12, fill=c["muted"], anchor="middle"))
    parts.append(f'<path d="M262 162 H318 M310 156 L318 162 L310 168" fill="none" '
                 f'stroke="{c["muted"]}" stroke-width="1.5"/>')

    # Right: the horizon.
    x0, panel_w, max_units = 340, 396, 25
    parts.append(text(x0, 30, f"{HORIZON_DAYS} days, until the next order lands", size=15,
                      weight=600, fill=c["ink"]))
    parts.append(text(x0, 50, f"Average {mean:.1f} units, but often more", size=12, fill=c["muted"]))
    ymax = max(horizon)
    slot = bars(parts, horizon, x0=x0, y0=76, width=panel_w, height=160, highlight_to=target,
                c=c, max_units=max_units, ymax=ymax)
    tx = x0 + (target + 1) * slot
    parts.append(f'<line x1="{tx:.1f}" y1="70" x2="{tx:.1f}" y2="236" stroke="{c["ink"]}" '
                 f'stroke-width="1.5" stroke-dasharray="4 3"/>')
    parts.append(text(tx + 6, 88, f"Stock to {target}", size=13, weight=600, fill=c["ink"]))
    parts.append(text(tx + 6, 106, f"covers {level:.0%} of outcomes", size=12, fill=c["muted"]))
    parts.append(text(x0 + panel_w / 2, 274, f"units sold over {HORIZON_DAYS} days",
                      size=11, fill=c["muted"], anchor="middle"))
    return svg(width, height, parts,
               f"Demand for one day and over {HORIZON_DAYS} days; stocking to {target} units "
               f"covers {level:.0%} of outcomes")


def borrowing_figure(c):
    width, height = 760, 260
    x0, y0, w, h = 64, 56, 660, 150
    days_max = 168
    parts = [
        text(24, 28, "How much the item's own history counts", size=15, weight=600, fill=c["ink"]),
        text(24, 46, "The rest comes from its category and the same item at your other stores",
             size=12, fill=c["muted"]),
    ]

    def px(days):
        return x0 + w * days / days_max

    def py(share):
        return y0 + h * (1 - share)

    for share in (0, 0.5, 1):
        parts.append(f'<line x1="{x0}" y1="{py(share):.1f}" x2="{x0 + w}" y2="{py(share):.1f}" '
                     f'stroke="{c["rule"]}" stroke-dasharray="{"" if share == 0 else "2 3"}"/>')
        parts.append(text(x0 - 8, py(share) + 4, f"{share:.0%}", size=11, fill=c["muted"], anchor="end"))
    # Area: own history (accent) over borrowed (soft).
    points = [(d, d / (d + PRIOR_DAYS)) for d in range(0, days_max + 1, 2)]
    line = " ".join(f"{px(d):.1f},{py(s):.1f}" for d, s in points)
    parts.append(f'<polygon points="{px(0):.1f},{py(1):.1f} {line} {px(days_max):.1f},{py(1):.1f}" '
                 f'fill="{c["soft"]}"/>')
    parts.append(f'<polyline points="{line}" fill="none" stroke="{c["accent"]}" stroke-width="2.5"/>')
    parts.append(text(px(20), py(0.86), "borrowed from similar items", size=12, fill=c["muted"]))
    parts.append(text(px(120), py(0.62), "its own sales", size=12, fill=c["accent"], weight=600))
    for days, label in ((14, "2 weeks"), (56, "8 weeks"), (126, "18 weeks")):
        share = days / (days + PRIOR_DAYS)
        parts.append(f'<circle cx="{px(days):.1f}" cy="{py(share):.1f}" r="4" fill="{c["accent"]}"/>')
        parts.append(text(px(days) + 8, py(share) + 16, f"{label}: {share:.0%}", size=12,
                          fill=c["ink"]))
    for days in (0, 28, 56, 84, 112, 140, 168):
        parts.append(text(px(days), y0 + h + 18, str(days), size=11, fill=c["muted"], anchor="middle"))
    parts.append(text(x0 + w / 2, y0 + h + 38, "in-stock days of history (recent days count more)",
                      size=11, fill=c["muted"], anchor="middle"))
    return svg(width, height, parts,
               "Share of the forecast that comes from the item's own history, by days of history")


def main() -> None:
    for name, draw in (("demand", demand_figure), ("borrowing", borrowing_figure)):
        for theme, colors in THEMES.items():
            (HERE / f"{name}-{theme}.svg").write_text(draw(colors), encoding="utf-8")
            print(f"wrote docs/images/{name}-{theme}.svg")


if __name__ == "__main__":
    main()
