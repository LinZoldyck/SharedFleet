"""Entretien et usure : kilométrage des véhicules, plan d'entretien, échéances et coût d'entretien au km.

Le kilométrage vient de trois sources, sans saisie en double :
- les états des lieux (location directe, Getaround via l'API, Turo via l'export CSV) ;
- les interventions du carnet d'entretien ;
- les relevés saisis à la main.
"""
from __future__ import annotations

import calendar
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy.orm import Session, selectinload

from ..models import Booking, Expense, Inspection, MaintenanceItem, MaintenanceRecord, OdometerReading, Vehicle
from ..timeutil import now

# Plan type d'un utilitaire diesel : valeurs courantes, à ajuster d'après le carnet du constructeur.
TEMPLATE = [
    ("Vidange + filtre à huile", 20000, 12),
    ("Filtre à air", 40000, 24),
    ("Filtre à gazole", 40000, 24),
    ("Filtre d'habitacle", 20000, 12),
    ("Plaquettes de frein avant", 40000, None),
    ("Disques de frein avant", 80000, None),
    ("Pneus", 40000, 60),
    ("Liquide de frein", None, 24),
    ("Kit de distribution", 150000, 120),
    ("Contrôle technique / pollution", None, 12),
]
COST_CATEGORIES = ("Entretien", "Réparation", "Pneus")  # catégories de « Coûts » comptées comme entretien
SOON_WEAR = 0.85  # au-delà de 85 % de l'intervalle : à prévoir
SOON_DAYS = 30  # échéance estimée dans moins de 30 jours : à prévoir
RATE_WINDOW = 180  # jours de relevés pris en compte pour le rythme d'utilisation
STATUS_ORDER = {"late": 0, "soon": 1, "unknown": 2, "ok": 3}
STATUS_LABELS = {"late": "En retard", "soon": "À prévoir", "unknown": "À renseigner", "ok": "OK"}


@dataclass
class Reading:
    day: date
    km: int
    source: str


@dataclass
class Due:
    item: MaintenanceItem
    status: str
    last_on: date | None = None
    last_km: int | None = None
    next_on: date | None = None
    next_km: int | None = None
    km_left: int | None = None
    days_left: int | None = None
    wear: float | None = None  # part de l'intervalle consommée (1 = échéance atteinte)
    eta: date | None = None  # date estimée de l'échéance (kilométrage projeté au rythme actuel, ou date)

    @property
    def label(self) -> str:
        return STATUS_LABELS[self.status]

    @property
    def wear_pct(self) -> int:
        return min(100, round(100 * (self.wear or 0)))


def add_months(d: date, months: int) -> date:
    month = d.month - 1 + months
    year, month = d.year + month // 12, month % 12 + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def readings(db: Session, org_id: int, vehicle_ids: list[int]) -> dict[int, list[Reading]]:
    """Relevés de compteur par véhicule, du plus ancien au plus récent (3 requêtes pour toute la flotte)."""
    found: dict[int, list[Reading]] = defaultdict(list)
    if not vehicle_ids:
        return found
    rows = (db.query(Inspection.mileage, Inspection.created_at, Booking.vehicle_id, Booking.source)
            .join(Booking, Inspection.booking_id == Booking.id)
            .filter(Booking.org_id == org_id, Booking.vehicle_id.in_(vehicle_ids), Inspection.mileage.isnot(None)))
    names = {"getaround": "état des lieux Getaround", "turo": "relevé Turo", "direct": "état des lieux"}
    for km, at, vid, source in rows:
        found[vid].append(Reading(at.date(), km, names.get(source, "état des lieux")))
    for r in db.query(MaintenanceRecord).filter(MaintenanceRecord.org_id == org_id, MaintenanceRecord.vehicle_id.in_(vehicle_ids),
                                                MaintenanceRecord.mileage.isnot(None)):
        found[r.vehicle_id].append(Reading(r.done_on, r.mileage, "carnet d'entretien"))
    for r in db.query(OdometerReading).filter(OdometerReading.org_id == org_id, OdometerReading.vehicle_id.in_(vehicle_ids)):
        found[r.vehicle_id].append(Reading(r.read_on, r.mileage, "relevé manuel"))
    for values in found.values():
        values.sort(key=lambda r: (r.day, r.km))
    return found


def current(values: list[Reading]) -> Reading | None:
    """Kilométrage actuel : le plus grand relevé (un compteur ne recule pas ; une faute de frappe basse est ignorée)."""
    return max(values, key=lambda r: (r.km, r.day)) if values else None


def km_at(values: list[Reading], day: date) -> int | None:
    """Kilométrage connu à une date : le plus grand relevé fait ce jour-là ou avant."""
    before = [r.km for r in values if r.day <= day]
    return max(before) if before else None


def km_per_day(values: list[Reading], today: date) -> float | None:
    """Rythme d'utilisation sur les derniers mois (au moins deux semaines de recul), sinon sur tout l'historique."""
    recent = [r for r in values if r.day >= today - timedelta(days=RATE_WINDOW)]
    for sample in (recent, values):
        if len(sample) >= 2:
            first, last = min(sample, key=lambda r: r.day), max(sample, key=lambda r: (r.km, r.day))
            span = (last.day - first.day).days
            if span >= 14 and last.km > first.km:
                return (last.km - first.km) / span
    return None


def due(item: MaintenanceItem, values: list[Reading], rate: float | None, today: date) -> Due:
    """Échéance d'un point du plan, à partir de la dernière intervention (carnet) ou du point de départ saisi."""
    last_on, last_km = item.base_on, item.base_km
    if item.records:
        latest = max(item.records, key=lambda r: (r.done_on, r.mileage or 0))
        if not last_on or latest.done_on >= last_on:
            last_on = latest.done_on
            last_km = latest.mileage if latest.mileage is not None else km_at(values, latest.done_on)
    reading = current(values)
    d = Due(item=item, status="unknown", last_on=last_on, last_km=last_km)
    wears, etas = [], []
    if item.interval_km and last_km is not None and reading:
        d.next_km = last_km + item.interval_km
        d.km_left = d.next_km - reading.km
        wears.append((reading.km - last_km) / item.interval_km)
        if rate:
            etas.append(today + timedelta(days=max(0, d.km_left) / rate))
    if item.interval_months and last_on:
        d.next_on = add_months(last_on, item.interval_months)
        d.days_left = (d.next_on - today).days
        wears.append((today - last_on).days / max(1, (d.next_on - last_on).days))
        etas.append(d.next_on)
    if not wears:
        return d
    d.wear, d.eta = max(wears), min(etas) if etas else None
    if (d.km_left is not None and d.km_left < 0) or (d.days_left is not None and d.days_left < 0):
        d.status = "late"
    elif d.wear >= SOON_WEAR or (d.eta and (d.eta - today).days <= SOON_DAYS):
        d.status = "soon"
    else:
        d.status = "ok"
    return d


def _urgency(d: Due):
    return STATUS_ORDER[d.status], d.eta or date.max, -(d.wear or 0)


def fleet(db: Session, org_id: int, vehicle_id: int | None = None) -> list[dict]:
    """Synthèse par véhicule actif : kilométrage, rythme, échéances triées par urgence, coût d'entretien au km."""
    today = now().date()
    q = db.query(Vehicle).filter(Vehicle.org_id == org_id)
    q = q.filter(Vehicle.id == vehicle_id) if vehicle_id else q.filter(Vehicle.active.is_(True))
    vehicles = q.order_by(Vehicle.name).all()
    ids = [v.id for v in vehicles]
    if not ids:
        return []
    items = defaultdict(list)
    for item in (db.query(MaintenanceItem).options(selectinload(MaintenanceItem.records))
                 .filter(MaintenanceItem.vehicle_id.in_(ids)).order_by(MaintenanceItem.id)):
        items[item.vehicle_id].append(item)
    all_readings = readings(db, org_id, ids)
    year_ago = today - timedelta(days=365)
    spent = defaultdict(float)
    for vid, amount in db.query(Expense.vehicle_id, Expense.amount).filter(
            Expense.org_id == org_id, Expense.vehicle_id.in_(ids), Expense.category.in_(COST_CATEGORIES),
            Expense.spent_on > year_ago):
        spent[vid] += amount
    for r in db.query(MaintenanceRecord).filter(MaintenanceRecord.vehicle_id.in_(ids), MaintenanceRecord.expense_id.is_(None),
                                                MaintenanceRecord.done_on > year_ago):
        spent[r.vehicle_id] += r.cost_ht or 0  # intervention dont le coût n'a pas été reporté dans « Coûts »
    out = []
    for v in vehicles:
        values = all_readings.get(v.id, [])
        reading, rate = current(values), km_per_day(values, today)
        dues = sorted((due(i, values, rate, today) for i in items[v.id]), key=_urgency)
        start_km = km_at(values, year_ago) or (values[0].km if values else None)
        km_year = reading.km - start_km if reading and start_km is not None else 0
        counts = {k: sum(1 for d in dues if d.status == k) for k in STATUS_ORDER}
        out.append({"vehicle": v, "reading": reading, "rate": rate, "km_month": rate * 30.44 if rate else None,
                    "dues": dues, "counts": counts, "status": dues[0].status if dues else "none",
                    "cost_year": round(spent[v.id], 2), "km_year": km_year,
                    "cost_per_km": spent[v.id] / km_year if km_year > 500 else None,
                    "readings": values})
    return out


def alert_count(db: Session, org_id: int) -> int:
    """Points en retard ou à prévoir sur la flotte (pastille du menu, bandeau du pilotage)."""
    if not db.query(MaintenanceItem.id).filter(MaintenanceItem.org_id == org_id).first():
        return 0  # aucun plan d'entretien : rien à calculer
    return sum(x["counts"]["late"] + x["counts"]["soon"] for x in fleet(db, org_id))


def apply_template(db: Session, vehicle: Vehicle) -> int:
    """Ajoute les points du plan type absents du plan du véhicule ; retourne le nombre de points ajoutés."""
    existing = {i.label.lower() for i in db.query(MaintenanceItem).filter_by(vehicle_id=vehicle.id)}
    added = 0
    for label, km, months in TEMPLATE:
        if label.lower() not in existing:
            db.add(MaintenanceItem(org_id=vehicle.org_id, vehicle_id=vehicle.id, label=label, interval_km=km,
                                   interval_months=months))
            added += 1
    return added
