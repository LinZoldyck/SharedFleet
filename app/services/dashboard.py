"""Indicateurs de pilotage : chiffre d'affaires, coûts, marge, taux d'occupation."""
import math
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session, selectinload

from ..models import Booking, Expense, Fine, Message, Vehicle
from ..timeutil import now
from . import fixed_costs, maintenance

MONTHS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]
PERIODS = {"mois": "Ce mois-ci", "precedent": "Mois dernier", "annee": "12 derniers mois"}



def _month_start(d: date, offset: int = 0) -> datetime:
    index = d.year * 12 + d.month - 1 + offset
    return datetime(index // 12, index % 12 + 1, 1)


def period_bounds(period: str) -> tuple[datetime, datetime]:
    today = now().date()
    if period == "precedent":
        return _month_start(today, -1), _month_start(today)
    if period == "annee":
        return _month_start(today, -11), _month_start(today, 1)
    return _month_start(today), _month_start(today, 1)


def _overlap_hours(b: Booking, start: datetime, end: datetime) -> float:
    return max(0.0, (min(b.ends_at, end) - max(b.starts_at, start)).total_seconds() / 3600)


def _fixed_costs(vehicles: list[Vehicle], start: datetime, end: datetime) -> float:
    """Charges fixes au prorata des jours de la période (voir services/fixed_costs)."""
    return fixed_costs.total(vehicles, start, end)


def _extras_by_kind(bookings) -> dict[str, float]:
    from .extra_revenue import label
    out: dict[str, float] = {}
    for b in bookings:
        for c in b.charges:
            out[label(c.kind)] = out.get(label(c.kind), 0.0) + c.amount_ht
    return out


def _platform_costs(b: Booking) -> float:
    """Charges propres à une location Getaround : frais de service HT + retenues."""
    return (b.platform_fee_ht or 0) + (b.deductions or 0) if b.is_platform else 0.0


def share(value: float, total: float) -> float | None:
    """Pourcentage de `value` dans `total` ; None si le total n'est pas strictement positif."""
    return 100 * value / total if total > 0 else None


def todo_counts(db: Session, org_id: int) -> dict:
    """Ce qui attend une action : messages de locataires, contraventions et entretien (pastilles du menu, bandeau du pilotage)."""
    return {
        "fines": db.query(Fine).filter(Fine.org_id == org_id, Fine.status.in_(("to_review", "matched", "unmatched"))).count(),
        "messages": db.query(Message).filter(Message.org_id == org_id, Message.direction == "in",
                                             Message.status.in_(("new", "draft", "escalated"))).count(),
        "maintenance": maintenance.alert_count(db, org_id),
    }


def compute(db: Session, org_id: int, period: str = "mois") -> dict:
    start, end = period_bounds(period)
    t = now()
    elapsed_end = min(end, t)  # on ne mesure l'occupation et les coûts fixes que sur le temps écoulé
    # Chargement groupé des relations : évite une requête par location et par véhicule (N+1).
    vehicles = db.query(Vehicle).options(selectinload(Vehicle.costs)).filter_by(org_id=org_id, active=True).all()
    bookings = (db.query(Booking).options(selectinload(Booking.charges), selectinload(Booking.vehicle),
                                          selectinload(Booking.customer))
                .filter(Booking.org_id == org_id, Booking.status != "cancelled").all())
    in_period = [b for b in bookings if start <= b.starts_at < end]

    revenue = {"getaround": 0.0, "turo": 0.0, "direct": 0.0}
    for b in in_period:
        revenue[b.source] += b.revenue_ht  # location + revenus complémentaires
    total_revenue = sum(revenue.values())
    expenses = db.query(Expense).filter(Expense.org_id == org_id, Expense.spent_on >= start.date(),
                                        Expense.spent_on < end.date()).all()
    # Getaround : les frais de service (HT) et les retenues sont des charges de la location
    platform = {"Frais de service Getaround": sum(b.platform_fee_ht or 0 for b in in_period if b.source == "getaround"),
                "Retenues Getaround (carburant, frais…)": sum(b.deductions or 0 for b in in_period if b.source == "getaround"),
                "Part Turo": sum(b.platform_fee_ht or 0 for b in in_period if b.source == "turo"),
                "Retenues Turo": sum(b.deductions or 0 for b in in_period if b.source == "turo")}
    platform = {k: v for k, v in platform.items() if v or "Getaround" in k}
    variable = sum(e.amount for e in expenses) + sum(platform.values())
    fixed = _fixed_costs(vehicles, start, elapsed_end)
    costs = variable + fixed
    by_category: dict[str, float] = {}
    for e in expenses:
        by_category[e.category] = by_category.get(e.category, 0) + e.amount
    for category, amount in platform.items():
        if amount:
            by_category[category] = amount
    for category, amount in fixed_costs.breakdown(vehicles, start, elapsed_end).items():
        by_category[f"{category} (fixe)"] = by_category.get(f"{category} (fixe)", 0) + amount

    span_hours = max(1.0, (elapsed_end - start).total_seconds() / 3600)
    per_vehicle = []
    for v in vehicles:
        mine = [b for b in bookings if b.vehicle_id == v.id]
        hours = sum(_overlap_hours(b, start, elapsed_end) for b in mine)
        rev = sum(b.revenue_ht for b in mine if start <= b.starts_at < end)
        cost = (_fixed_costs([v], start, elapsed_end) + sum(e.amount for e in expenses if e.vehicle_id == v.id)
                + sum(_platform_costs(b) for b in mine if start <= b.starts_at < end))
        per_vehicle.append({"vehicle": v, "occupancy": min(100.0, 100 * hours / span_hours), "revenue": rev,
                            "costs": cost, "margin": rev - cost,
                            "count": sum(1 for b in mine if start <= b.starts_at < end)})
    occupancy = sum(x["occupancy"] for x in per_vehicle) / len(per_vehicle) if per_vehicle else 0.0
    # Part de chaque véhicule dans le total de la flotte (CA, coûts, marge). Sans total positif, une part n'a pas de
    # sens (division par zéro, ou marge totale négative) : elle vaut None et s'affiche « — ».
    fleet = {key: sum(x[key] for x in per_vehicle) for key in ("revenue", "costs", "margin")}
    for x in per_vehicle:
        x["share"] = {key: share(x[key], fleet[key]) for key in fleet}
    fleet["margin_rate"] = share(fleet["margin"], fleet["revenue"])
    rented_days = sum(_overlap_hours(b, start, elapsed_end) for b in bookings) / 24

    # Série mensuelle sur 12 mois (pour les graphiques)
    months = []
    year_start = _month_start(t.date(), -11)
    year_expenses = db.query(Expense.spent_on, Expense.amount).filter(
        Expense.org_id == org_id, Expense.spent_on >= year_start.date()).all()
    for i in range(-11, 1):
        m_start, m_end = _month_start(t.date(), i), _month_start(t.date(), i + 1)
        m_book = [b for b in bookings if m_start <= b.starts_at < m_end]
        m_exp = sum(amount for spent_on, amount in year_expenses if m_start.date() <= spent_on < m_end.date())
        g = sum(b.revenue_ht for b in m_book if b.source == "getaround")
        tu = sum(b.revenue_ht for b in m_book if b.source == "turo")
        d = sum(b.revenue_ht for b in m_book if b.source == "direct")
        c = m_exp + _fixed_costs(vehicles, m_start, min(m_end, t)) + sum(_platform_costs(b) for b in m_book)
        months.append({"label": f"{MONTHS[m_start.month - 1]} {m_start.year % 100:02d}", "short": MONTHS[m_start.month - 1],
                       "getaround": g, "turo": tu, "direct": d, "revenue": g + tu + d, "costs": c, "margin": g + tu + d - c})

    upcoming = sorted((b for b in bookings if b.ends_at >= t and b.status in ("confirmed", "in_progress")),
                      key=lambda b: b.starts_at)[:6]
    return {
        "period": period, "start": start, "end": end - timedelta(days=1),
        "revenue": total_revenue, "revenue_by_source": revenue,
        "direct_share": 100 * revenue["direct"] / total_revenue if total_revenue else 0,
        "costs": costs, "fixed_costs": fixed, "variable_costs": variable, "costs_by_category": by_category,
        "margin": total_revenue - costs,
        "margin_rate": 100 * (total_revenue - costs) / total_revenue if total_revenue else 0,
        "occupancy": occupancy, "bookings_count": len(in_period),
        "revenue_per_rented_day": total_revenue / rented_days if rented_days >= 0.5 else 0,
        "per_vehicle": per_vehicle, "fleet": fleet, "months": months, "upcoming": upcoming,
        "costs_share_of_revenue": share(costs, total_revenue),
        # Estimation limitée aux locations : TVA collectée, et TVA déductible sur les frais de service Getaround.
        # La TVA des autres dépenses (saisies HT dans « Coûts ») n'y figure pas.
        "extras_ht": sum(b.extras_ht for b in in_period),
        "extras_by_kind": _extras_by_kind(in_period),
        "vat": {"collected": round(sum(b.vat_collected for b in in_period), 2),
                "deductible_fees": round(sum(b.platform_fee_vat for b in in_period if b.is_platform), 2),
                "payouts": round(sum(b.payout or 0 for b in in_period if b.is_platform), 2)},
        "has_turo": any(b.source == "turo" for b in bookings),
        "todo": todo_counts(db, org_id),
    }


def nice_scale(maximum: float, steps: int = 4) -> list[float]:
    """Graduations « rondes » d'un axe allant de 0 à au moins `maximum`."""
    if maximum <= 0:
        return [0, 1]
    raw = maximum / steps
    magnitude = 10 ** math.floor(math.log10(raw))
    step = next(m * magnitude for m in (1, 2, 2.5, 5, 10) if m * magnitude >= raw)
    return [step * i for i in range(steps + 1)]
