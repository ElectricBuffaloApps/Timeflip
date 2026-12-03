"""Report and timesheet data built from the local copy."""
from __future__ import annotations

import csv
import io
from decimal import ROUND_HALF_UP, Decimal
from datetime import date, datetime, timedelta

CURRENCY_SYMBOLS = {"POUND": "£", "EURO": "€", "DOLLAR": "$", "YEN": "¥", "YUAN": "¥"}
NO_CLIENT = "No client"


def currency_symbol(code: str | None) -> str:
    if not code:
        return ""
    return CURRENCY_SYMBOLS.get(code, code + " ")


def local_midnight(d: date) -> datetime:
    return datetime(d.year, d.month, d.day).astimezone()


def days_between(start: date, end: date) -> list[date]:
    """Inclusive list of dates."""
    return [start + timedelta(days=n) for n in range((end - start).days + 1)]


def segments_by_day(store, start: date, end: date) -> list[tuple[date, dict]]:
    """Every tracked segment in the range, split at local midnight."""
    out = []
    for d in days_between(start, end):
        for seg in store.segments(local_midnight(d), local_midnight(d + timedelta(days=1))):
            out.append((d, seg))
    return out


def amount(seg: dict) -> float:
    if not seg["billable"] or not seg["hourly_rate"]:
        return 0.0
    return seg["seconds"] / 3600 * float(seg["hourly_rate"])


def build_report(store, start: date, end: date, group: str = "task") -> dict:
    """Seconds per day per task (or per client), with totals and billable amounts."""
    days = days_between(start, end)
    index = {d: n for n, d in enumerate(days)}
    series: dict[str, dict] = {}
    totals_by_currency: dict[str, float] = {}
    for d, seg in segments_by_day(store, start, end):
        name = seg["task"] if group == "task" else (seg["client"] or NO_CLIENT)
        s = series.setdefault(name, {"name": name, "values": [0] * len(days), "total": 0, "amounts": {}})
        s["values"][index[d]] += seg["seconds"]
        s["total"] += seg["seconds"]
        a = amount(seg)
        if a:
            sym = currency_symbol(seg["currency"])
            s["amounts"][sym] = s["amounts"].get(sym, 0) + a
            totals_by_currency[sym] = totals_by_currency.get(sym, 0) + a
    ordered = sorted(series.values(), key=lambda s: -s["total"])
    return {
        "days": [d.isoformat() for d in days],
        "series": ordered,
        "total_seconds": sum(s["total"] for s in ordered),
        "amounts": {k: round(v, 2) for k, v in totals_by_currency.items()},
    }


def timesheet_rows(store, start: date, end: date, client: str | None = None) -> list[dict]:
    excluded = store.excluded_ids()
    comments = store.notes()
    # Tracked entries under the minimum length aren't counted: a cube knocked or flipped by mistake isn't work,
    # and mustn't be rounded up to a quarter of an hour. Entries typed in by hand are always counted. A month
    # already invoiced keeps the limit it was invoiced with, so its timesheet goes on matching the invoice; one
    # invoiced before the limit was recorded counts everything, unless web.settle_short_rule has worked it out.
    too_short = getattr(store, "min_entry_seconds", 0)
    invoiced = store.invoiced_limits()
    rows = []
    for d, seg in segments_by_day(store, start, end):
        seg_client = seg["client"] or NO_CLIENT
        if client and seg_client.lower() != client.lower():
            continue
        local_start, local_end = seg["start"].astimezone(), seg["end"].astimezone()
        is_excluded = seg["id"] in excluded
        note = ""
        if seg["manual"]:
            note = "added by hand"
        elif seg["original"]:
            o = seg["original"]
            os_, oe = o["start"].astimezone(), o["end"].astimezone()
            when = f"{os_:%H:%M}–{oe:%H:%M}"
            if os_.date() != seg["entry_start"].astimezone().date():
                when = f"{os_:%a %d %b} {when}"
            note = f"was {when}" + (f", {o['task']}" if o["task_changed"] else "")
        es, ee = seg["entry_start"].astimezone(), seg["entry_end"].astimezone()
        short = False
        if not seg["manual"]:
            monday = d - timedelta(days=d.weekday())   # a week belongs to the month its Monday is in
            fixed = [invoiced[k] or 0 for k in {(seg_client.lower(), f"{d:%Y-%m}"), (seg_client.lower(), f"{monday:%Y-%m}")}
                     if k in invoiced]
            limit = min(fixed) if fixed else too_short
            short = bool(limit) and (seg["entry_end"] - seg["entry_start"]).total_seconds() < limit
        is_excluded = is_excluded or short
        rows.append({
            "short": short,
            "id": seg["id"],
            "task_id": seg["task_id"],
            "adjusted": seg["adjusted"],
            "manual": seg["manual"],
            "note": note,
            "comment": comments.get(seg["id"], ""),   # the user's own note on the entry
            "entry_date": es.date().isoformat(),
            "entry_start": es.strftime("%H:%M"),
            "entry_end": ee.strftime("%H:%M"),
            "excluded": is_excluded,
            "seconds": seg["seconds"],
            "date": d.isoformat(),
            "start": local_start.strftime("%H:%M"),
            "end": local_end.strftime("%H:%M"),
            "client": seg_client,
            "task": seg["task"],
            "hours": round(seg["seconds"] / 3600, 2),
            "billable": seg["billable"],
            "rate": seg["hourly_rate"] if seg["billable"] else None,
            "currency": currency_symbol(seg["currency"]).strip(),
            "amount": 0.0 if is_excluded else round(amount(seg), 2),
        })
    return rows


def timesheet_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Start", "End", "Client", "Task", "Hours", "Billable", "Rate", "Currency", "Amount",
                "Excluded", "Note", "Your note"])
    for r in rows:
        w.writerow([r["date"], r["start"], r["end"], r["client"], r["task"], f"{r['hours']:.2f}",
                    "Yes" if r["billable"] else "No", "" if r["rate"] is None else r["rate"],
                    r["currency"], f"{r['amount']:.2f}", "Yes" if r["excluded"] else "", r["note"], r.get("comment", "")])
    rows = [r for r in rows if not r["excluded"]]
    total_hours = sum(r["hours"] for r in rows)
    currencies = {r["currency"] for r in rows if r["amount"]}
    if len(currencies) <= 1:
        total_amount = f"{sum(r['amount'] for r in rows):.2f}"
        currency = currencies.pop() if currencies else ""
    else:  # never add up different currencies
        total_amount, currency = "", "mixed"
    w.writerow(["Total", "", "", "", "", f"{total_hours:.2f}", "", "", currency, total_amount])
    return buf.getvalue()


# ---------- monthly invoices: by day or by week ----------

BILLING_STYLES = ("hourly", "day", "week", "monthly")
ROUNDING_MODES = ("none", "nearest", "up", "down")


def round_seconds(seconds: int, block_minutes: int, mode: str) -> int:
    if mode == "none" or not block_minutes or seconds <= 0:
        return seconds
    block = block_minutes * 60
    whole, rest = divmod(seconds, block)
    if mode == "up":
        whole += 1 if rest else 0
    elif mode == "nearest":
        whole += 1 if rest * 2 >= block else 0
    return whole * block


def month_range(year: int, month: int, style: str) -> tuple[date, date]:
    """Dates an invoice for this month covers.

    By week: every week whose Monday falls in the month, so the last week can run into the next month
    (and the days before the month's first Monday belong to the previous month's invoice).
    """
    first = date(year, month, 1)
    last = (date(year + (month == 12), month % 12 + 1, 1)) - timedelta(days=1)
    if style != "week":
        return first, last
    first_monday = first + timedelta(days=(7 - first.weekday()) % 7)
    last_monday = last - timedelta(days=last.weekday())
    return first_monday, last_monday + timedelta(days=6)


def invoice(store, client: str, year: int, month: int, style: str,
            block_minutes: int = 15, rounding: str = "none") -> dict:
    """Entries grouped by day (and by week for weekly clients), with day totals rounded to the block."""
    start, end = month_range(year, month, style)
    rows = timesheet_rows(store, start, end, client)
    rolled = store.rolled()
    for r in rows:   # rolled over: listed here, not charged; its time joins the carried-over balance
        r["rolled"] = r["id"] in rolled
    by_day: dict[str, list[dict]] = {}
    for r in rows:
        by_day.setdefault(r["date"], []).append(r)

    def day_entry(d: date) -> dict:
        entries = by_day.get(d.isoformat(), [])
        charged = [r for r in entries if not r["excluded"]]
        actual = sum(r["seconds"] for r in charged if not r["rolled"])
        billed = round_seconds(actual, block_minutes, rounding)
        # What rolling over took off this day's charge (rounded, so it matches what the invoice lost).
        everything = round_seconds(sum(r["seconds"] for r in charged), block_minutes, rounding)
        return {"date": d.isoformat(), "entries": entries, "actual_s": actual, "billed_s": billed,
                "rolled_s": everything - billed}

    groups = []
    if style == "week":
        monday = start
        while monday <= end:
            days = [day_entry(monday + timedelta(days=n)) for n in range(7)]
            days = [d for d in days if d["entries"]]
            groups.append({"label": f"Week commencing {monday:%a %d %b %Y}", "days": days, "monday": monday.isoformat(),
                           "billed_s": sum(d["billed_s"] for d in days)})
            monday += timedelta(days=7)
    else:
        days = [day_entry(d) for d in days_between(start, end)]
        days = [d for d in days if d["entries"]]
        groups.append({"label": None, "days": days, "billed_s": sum(d["billed_s"] for d in days)})
    all_days = [d for g in groups for d in g["days"]]
    return {
        "client": client, "style": style, "start": start.isoformat(), "end": end.isoformat(),
        "month": f"{year}-{month:02d}", "block_minutes": block_minutes, "rounding": rounding,
        "groups": groups,
        "days_worked": sum(1 for d in all_days if d["billed_s"] > 0),
        "total_billed_s": sum(g["billed_s"] for g in groups),
        "rolled_s": sum(d["rolled_s"] for d in all_days),
        "total_actual_s": sum(d["actual_s"] for d in all_days),
    }


def day_weeks(inv: dict) -> list[dict]:
    """A by-the-day month split into its weeks, Monday to Sunday: [{"monday": date, "days": [...]}].

    Every week that touches the month is there, including one with nothing recorded, so a timesheet shows the
    whole month week by week and an empty week can be seen to be empty.
    """
    start, end = date.fromisoformat(inv["start"]), date.fromisoformat(inv["end"])
    by_monday: dict[date, list[dict]] = {}
    for g in inv["groups"]:
        for d in g["days"]:
            day = date.fromisoformat(d["date"])
            by_monday.setdefault(day - timedelta(days=day.weekday()), []).append(d)
    weeks, monday = [], start - timedelta(days=start.weekday())
    while monday <= end:
        weeks.append({"monday": monday, "from": max(monday, start), "to": min(monday + timedelta(days=6), end),
                      "days": by_monday.get(monday, [])})
        monday += timedelta(days=7)
    return weeks


def smooth_weeks(inv: dict) -> list[int]:
    """The month's charged time spread evenly over its weeks, in whole blocks, adding up to exactly the same total.

    Blocks that don't divide evenly go to the weeks with the most real time (earlier weeks on a tie).
    """
    weeks = [g["billed_s"] for g in inv["groups"]]
    if not weeks:
        return []
    total = sum(weeks)
    block = (inv.get("block_minutes") or 15) * 60
    units, rest = divmod(total, block)
    base, extra = divmod(units, len(weeks))
    order = sorted(range(len(weeks)), key=lambda i: (-weeks[i], i))
    out = [(base + (1 if i in order[:extra] else 0)) * block for i in range(len(weeks))]
    out[order[0]] += rest   # anything short of a whole block (only without rounding) stays on the busiest week
    return out


def pence(value: float) -> float:
    """Money to the penny, with a half penny rounded up (112.625 is 112.63, as a person would write it)."""
    return float(Decimal(repr(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def week_commencing(monday: date) -> str:
    return f"W/C {ordinal(monday.day)} {monday:%b %Y}"


# ---------- hourly rates that change from a date ----------

def rate_changes(c: dict | None) -> list[dict]:
    """A client's later hourly rates, earliest first: [{"from": "YYYY-MM-DD", "rate": 45.0}]. The client's own "rate"
    is the one in force before the first of them."""
    return sorted((x for x in (c or {}).get("rate_changes") or [] if x.get("from")), key=lambda x: x["from"])


def rate_on(c: dict | None, day: date | str) -> float | None:
    """A client's hourly rate on a day: the latest change starting on or before it, else the rate it started on."""
    if not c:
        return None
    day = day if isinstance(day, str) else day.isoformat()
    rate = c.get("rate")
    for x in rate_changes(c):
        if x["from"] <= day:
            rate = x["rate"]
    return rate


def has_rate(c: dict | None) -> bool:
    """Whether a client has an hourly rate at all, from the start or from a later date."""
    return bool(c) and (bool(c.get("rate")) or any(x.get("rate") for x in rate_changes(c)))


def rate_periods(c: dict | None, start: date, end: date) -> list[tuple[date, date, float | None]]:
    """The rates in force from start to end (inclusive): [(first day, last day, rate)], earliest first. Just one
    when the rate doesn't change in between."""
    out: list[tuple[date, date, float | None]] = []
    edges = sorted({date.fromisoformat(x["from"]) for x in rate_changes(c)
                    if start < date.fromisoformat(x["from"]) <= end})
    first = start
    for edge in edges + [end + timedelta(days=1)]:
        rate = rate_on(c, first)
        if out and out[-1][2] == rate:   # a change to the same rate isn't a change
            out[-1] = (out[-1][0], edge - timedelta(days=1), rate)
        else:
            out.append((first, edge - timedelta(days=1), rate))
        first = edge
    return out


def rate_text(c: dict | None, start: date, end: date) -> str:
    """The hourly rate for a stretch of days, in words: "£40.00 an hour", or "£40.00 an hour, £45.00 from
    15/01/2027" when it changes. Empty if there's no rate at all."""
    periods = rate_periods(c, start, end)
    if not any(r for _, _, r in periods):
        return ""
    gbp = lambda r: f"£{r:,.2f}" if r else "no rate"
    out = f"{gbp(periods[0][2])} an hour" if periods[0][2] else "no rate"
    return out + "".join(f", {gbp(r)} from {a:%d/%m/%Y}" for a, _, r in periods[1:])


def _days_text(a: date, b: date) -> str:
    """The days of a week a line covers: "Mon to Wed", or "Thu" for one day."""
    return f"{a:%a}" if a == b else f"{a:%a} to {b:%a}"


def spread(total: int, weights: list[int], real: list[int], block: int) -> list[int]:
    """total seconds shared out in proportion to weights, in whole blocks, adding up to exactly total.

    Blocks that don't share out evenly go to the largest remainders, then to the most real time (earlier on a tie);
    anything short of a whole block goes to the one with the most real time.
    """
    units, rest = divmod(total, block)
    whole = sum(weights)
    out = [units * w // whole for w in weights]
    order = sorted(range(len(weights)), key=lambda i: (-(units * weights[i] % whole), -real[i], i))
    for i in order[:units - sum(out)]:
        out[i] += 1
    out = [u * block for u in out]
    out[min(range(len(weights)), key=lambda i: (-real[i], i))] += rest
    return out


def _smooth_by_rate(inv: dict, c: dict, parts: list[list[tuple]]) -> list[list[int]]:
    """smooth_weeks for a month the rate changes in. Each rate's hours are spread over the days it was in force, in
    whole blocks, so the hours charged at each rate stay exactly as worked. parts: each week's rate periods.
    Returns each week's seconds, one figure per period."""
    block = (inv.get("block_minutes") or 15) * 60
    out = [[0] * len(p) for p in parts]
    for a, b, _ in rate_periods(c, date.fromisoformat(inv["start"]), date.fromisoformat(inv["end"])):
        members, total = [], 0
        for i, (g, week) in enumerate(zip(inv["groups"], parts)):
            for k, (pa, pb, _) in enumerate(week):
                if a <= pa <= b:
                    real = sum(d["billed_s"] for d in g["days"] if pa.isoformat() <= d["date"] <= pb.isoformat())
                    members.append((i, k, (pb - pa).days + 1, real))
                    total += real
        if members:
            shares = spread(total, [m[2] for m in members], [m[3] for m in members], block)
            for (i, k, _, _), share in zip(members, shares):
                out[i][k] = share
    return out


def invoice_lines(inv: dict, rate: float | None = None, smooth: bool = False) -> list[dict]:
    """One invoice line per billed day (by-the-day clients) or per week (by-the-week clients).

    rate is the client's hourly rate; any later rates are in inv["rate_changes"] (see rate_on). Each day is charged
    at the rate in force on it, so a week the rate changes in gets a line for each rate, saying which days it
    covers. Carried-over hours are charged at the rate of the week they're added to (the later one if it changes
    that week), or of the month's last day if they're not in a week.

    smooth: by-the-week clients only, the weeks evened out (see smooth_weeks).
    """
    c = {"rate": rate, "rate_changes": inv.get("rate_changes") or []}
    changes = bool(c["rate_changes"]) and bool(inv.get("start"))
    end = date.fromisoformat(inv["end"]) if inv.get("end") else None
    lines = []
    by_day = inv["style"] != "week"

    parts = []   # by the week: each week's rate periods (just one for a week the rate doesn't change in)
    for g in inv["groups"] if not by_day else []:
        monday = date.fromisoformat(g["monday"]) if changes and g.get("monday") else None
        parts.append(rate_periods(c, monday, monday + timedelta(days=6)) if monday else [])
    smoothed = by_rate = None
    if smooth and not by_day:
        if changes and len(rate_periods(c, date.fromisoformat(inv["start"]), end)) > 1:
            by_rate = _smooth_by_rate(inv, c, parts)
        else:
            smoothed = smooth_weeks(inv)

    def add(who: str, detail: str, seconds: int, day: str | None = None, at: date | str | None = None) -> None:
        if seconds <= 0:
            return
        r = rate_on(c, at) if changes and at else rate
        hours = round(seconds / 3600, 2)
        line = {"description": f"{who} Hourly Rate", "detail": detail, "hours": hours, "rate": r,
                "amount": pence(hours * r) if r else None}
        if day and by_day:   # which week a day's line belongs to, so the invoice can show the weeks
            d = date.fromisoformat(day)
            line["week"] = (d - timedelta(days=d.weekday())).isoformat()
        lines.append(line)

    for al in inv.get("allowances") or []:   # carried-over hours added this month, in the weeks with spare room
        who = f"{inv['client']} – {al['name']}" if al["scope"] == "task" else inv["client"]
        for w in al["carry"]["by_week"]:
            monday = date.fromisoformat(w["monday"])
            add(who, f"Carried over, {week_commencing(monday)}", w["seconds"], w["monday"],
                min(monday + timedelta(days=6), end) if end else None)
        add(who, "Carried over from earlier months", al["carry"]["unplaced_s"], at=end)
    for i, g in enumerate(inv["groups"]):
        if inv["style"] == "week":
            label = week_commencing(date.fromisoformat(g["monday"])) if g.get("monday") else g["label"]
            if len(parts[i]) > 1:   # the rate changes this week: a line for each rate
                for k, (a, b, _) in enumerate(parts[i]):
                    secs = (by_rate[i][k] if by_rate else
                            sum(d["billed_s"] for d in g["days"] if a.isoformat() <= d["date"] <= b.isoformat()))
                    add(inv["client"], f"{label}, {_days_text(a, b)}", secs, at=a)
            else:
                add(inv["client"], label, by_rate[i][0] if by_rate and by_rate[i] else
                    smoothed[i] if smoothed else g["billed_s"], at=g.get("monday"))
        else:
            for d in g["days"]:
                add(inv["client"], f"{date.fromisoformat(d['date']):%d/%m/%Y}", d["billed_s"], d["date"], d["date"])
    return lines


# ---------- money from the per-client rates in Settings ----------

def _client_conf(clients_conf: dict, client: str | None) -> dict | None:
    if not client:
        return None
    for name, c in (clients_conf or {}).items():
        # Monthly-income clients aren't priced per hour; see month_summary.
        if name.lower() == client.lower() and has_rate(c) and c.get("billing") != "monthly":
            return c
    return None


def money_summary(store, start: date, end: date, clients_conf: dict) -> dict:
    """Earnings (paying clients) and imagined value (own-business clients) for a date range.

    Per client, each day's charged time is rounded the same way as its invoices, then priced at the rate in force
    that day. Per task the figures are before rounding, so they can differ from the client totals by a few pence.
    """
    per_client_day: dict[str, dict[str, int]] = {}
    by_task: dict[str, dict] = {}
    from_bank = store.lieu_entry_ids()   # banked hours added to a day: already counted when they were worked
    for r in timesheet_rows(store, start, end):
        conf = _client_conf(clients_conf, r["client"] if r["client"] != NO_CLIENT else None)
        if r["excluded"] or not conf or r["id"] in from_bank:
            continue
        days = per_client_day.setdefault(r["client"], {})
        days[r["date"]] = days.get(r["date"], 0) + r["seconds"]
        t = by_task.setdefault(r["task"], {"amount": 0.0, "notional": bool(conf.get("notional"))})
        t["amount"] += r["seconds"] / 3600 * float(rate_on(conf, r["date"]) or 0)
    by_client, earned, value = [], 0.0, 0.0
    for client, days in per_client_day.items():
        conf = _client_conf(clients_conf, client)
        billed: dict[float, int] = {}   # time charged at each rate
        for day, sec in days.items():
            rate = float(rate_on(conf, day) or 0)
            billed[rate] = billed.get(rate, 0) + round_seconds(sec, conf.get("block_minutes", 15),
                                                               conf.get("rounding", "none"))
        amount = round(sum(secs / 3600 * rate for rate, secs in billed.items()), 2)
        notional = bool(conf.get("notional"))
        by_client.append({"client": client, "amount": amount, "notional": notional})
        if notional:
            value += amount
        else:
            earned += amount
    return {
        "earned": round(earned, 2), "value": round(value, 2),
        "by_client": sorted(by_client, key=lambda c: (c["notional"], -c["amount"])),
        "by_task": {k: {"amount": round(v["amount"], 2), "notional": v["notional"]} for k, v in by_task.items()},
    }


# ---------- monthly income and effective hourly rate ----------

def income_for_month(incomes: dict, client: str, month: str) -> tuple[float | None, bool]:
    """(amount, carried) for a client in 'YYYY-MM': the month's own figure, else the latest earlier one."""
    entries = {}
    for name, months in (incomes or {}).items():
        if name.lower() == client.lower():
            entries = months
    if month in entries:
        return float(entries[month]), False
    earlier = sorted(m for m in entries if m < month)
    return (float(entries[earlier[-1]]), True) if earlier else (None, False)


def month_summary(store, year: int, month: int, clients_conf: dict, incomes: dict) -> dict:
    """Per client for one calendar month: hours, and earned money / effective rate / imagined value."""
    start, end = month_range(year, month, "day")
    key = f"{year}-{month:02d}"
    hours: dict[str, int] = {}
    for r in timesheet_rows(store, start, end):
        if not r["excluded"] and r["client"] != NO_CLIENT:
            hours[r["client"]] = hours.get(r["client"], 0) + r["seconds"]
    money = money_summary(store, start, end, clients_conf)
    priced = {c["client"].lower(): c for c in money["by_client"]}
    names = set(hours) | {n for n, c in (clients_conf or {}).items() if c.get("billing") == "monthly"}
    rows, earned, value = [], 0.0, 0.0
    for name in sorted(names, key=str.lower):
        conf = next((c for n, c in (clients_conf or {}).items() if n.lower() == name.lower()), {})
        secs = hours.get(name, 0)
        row = {"client": name, "seconds": secs, "kind": "none", "amount": None, "rate": None}
        if conf.get("billing") == "monthly":
            income, carried = income_for_month(incomes, name, key)
            row.update(kind="monthly", amount=income, carried=carried,
                       rate=round(income / (secs / 3600), 2) if income and secs else None)
            earned += income or 0
        elif name.lower() in priced:
            p = priced[name.lower()]
            row.update(kind="imagined" if p["notional"] else "hourly", amount=p["amount"],
                       rate=rate_on(conf, end) or rate_on(conf, start), rate_text=rate_text(conf, start, end))
            if p["notional"]:
                value += p["amount"]
            else:
                earned += p["amount"]
        rows.append(row)
    total_secs = sum(hours.values())
    return {"month": key, "clients": rows, "earned": round(earned, 2), "value": round(value, 2),
            "seconds": total_secs}


# ---------- income and time targets ----------

def _prev_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _client_seconds(store, start: date, end: date) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in timesheet_rows(store, start, end):
        if not r["excluded"] and r["client"] != NO_CLIENT:
            out[r["client"].lower()] = out.get(r["client"].lower(), 0) + r["seconds"]
    return out


def estimate_rate(store, client: str, year: int, month: int, incomes: dict) -> float | None:
    """Last month's effective hourly rate for a monthly-income client (its income ÷ its hours)."""
    py, pm = _prev_month(year, month)
    income, _ = income_for_month(incomes, client, f"{py}-{pm:02d}")
    secs = _client_seconds(store, *month_range(py, pm, "day")).get(client.lower(), 0)
    return round(income / (secs / 3600), 2) if income and secs else None


def targets_summary(store, today: date, conf: dict) -> dict:
    """Progress against the income targets (real money only) and per-client time targets."""
    clients_conf = conf.get("clients", {}) or {}
    incomes = conf.get("monthly_income", {}) or {}
    targets = conf.get("targets", {}) or {}
    week_starts = conf.get("week_starts", "monday")
    from .limits import WEEKDAYS
    week_start = today - timedelta(days=(today.weekday() - WEEKDAYS.index(week_starts)) % 7)
    month_start, month_end = month_range(today.year, today.month, "day")
    periods = {"day": (today, today), "week": (week_start, week_start + timedelta(days=6)),
               "month": (month_start, month_end)}
    monthly = [n for n, c in clients_conf.items() if c.get("billing") == "monthly"]
    rates = {n: estimate_rate(store, n, today.year, today.month, incomes) for n in monthly}

    income_rows = []
    for period, (start, end) in periods.items():
        target = (targets.get("income") or {}).get(period)
        money = money_summary(store, start, end, clients_conf)
        earned, estimated, notes = money["earned"], 0.0, []
        secs = _client_seconds(store, start, end)
        for name in monthly:
            if period == "month":
                income, carried = income_for_month(incomes, name, f"{today.year}-{today.month:02d}")
                if income:
                    if carried:
                        estimated += income
                        notes.append(f"{name} estimated from last month")
                    else:
                        earned += income
            elif secs.get(name.lower()):
                if rates[name]:
                    estimated += secs[name.lower()] / 3600 * rates[name]
                    notes.append(f"{name} at last month's £{rates[name]:.2f}/hour")
                else:
                    notes.append(f"{name} not included (no rate from last month yet)")
        rest_day = period == "day" and today.weekday() >= 5 and not targets.get("weekends")
        total = round(earned + estimated, 2)
        income_rows.append({"period": period, "target": target, "amount": total, "estimated": round(estimated, 2),
                            "notes": notes, "rest_day": rest_day})

    time_rows = []
    for client, t in sorted((targets.get("hours") or {}).items(), key=lambda kv: kv[0].lower()):
        for period, (start, end) in periods.items():
            hours = (t or {}).get(period)
            if hours:
                secs = _client_seconds(store, start, end).get(client.lower(), 0)
                time_rows.append({"client": client, "period": period, "target_hours": float(hours), "seconds": secs})
    return {"income": income_rows, "time": time_rows}
