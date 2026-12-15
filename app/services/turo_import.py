"""Import des voyages Turo à partir de l'export CSV « Revenus des voyages » (Turo n'a pas d'API pour les loueurs).

Clé : numéro de réservation Turo → réimporter le même fichier ne crée jamais de doublon.
- « Total des revenus » = somme versée par Turo (le virement).
- Les colonnes de frais (distance supplémentaire, retard, nettoyage, carburant…) deviennent des revenus
  complémentaires ; un montant négatif hors prix est une retenue.
- Le reste du virement est le prix de la location. Le CA est reconstitué avec la part prélevée par Turo, réglable
  (Réglages → Turo) ; à 0 %, le CA de la location est égal à ce que Turo verse.
- Les relevés du compteur deviennent les états des lieux de départ et de retour (jamais écrasés).
Aucun SMS ni e-mail n'est envoyé, le calendrier Getaround n'est pas touché.
"""
import csv
import io
import re
from datetime import datetime

from sqlalchemy.orm import Session

from ..models import Booking, Inspection, Organization, Vehicle
from . import extra_revenue, getaround, getaround_money, settings
from .getaround import normalize_plate
from .getaround_import import ImportDataError, Row, _decide, _plain
from .getaround_import import apply as _apply_rows

SOURCE = "turo"
EXAMPLE = ("Exportez vos voyages depuis Turo (Gains → Exporter les revenus des voyages, fichier CSV), "
           "puis choisissez le fichier ou collez son contenu.")

# Colonnes de frais → type de revenu complémentaire (libellé Turo conservé)
EXTRA_COLUMNS = {
    "Livraison": "autre", "Distance supplémentaire": "km_supplementaires", "Suppléments": "autre",
    "Frais d’annulation": "autre", "Utilisation supplémentaire": "retard", "Pénalités de retard": "retard",
    "Frais pour retour problématique": "autre", "Frais d’exploitation aéroportuaire": "autre",
    "Crédit de stationnement à l’aéroport": "autre", "Péages et contraventions": "refacturation_amende",
    "Recharge du véhicule pendant le voyage": "carburant", "Recharge du véhicule à la fin du voyage": "carburant",
    "Tabagisme": "nettoyage", "Nettoyage": "nettoyage", "Pénalités (payées à l’hôte)": "dommages",
    "Remboursement des frais de carburant": "carburant", "Frais de carburant": "carburant", "Autres frais": "autre",
}
REQUIRED = ("Numéro de réservation", "Véhicule", "Début du voyage", "Fin du voyage", "Statut du voyage",
            "Total des revenus")


def _key(name: str) -> str:
    return _plain(name)  # sans accents ni apostrophes typographiques : « Frais d’annulation » = « Frais d'annulation »


def _money(value: str) -> float:
    """« 1 234,50 € » → 1234.5 ; « -5,00 € » ou « (5,00 €) » → -5.0 ; vide → 0."""
    text = str(value or "").strip()
    negative = text.startswith("-") or text.startswith("(")
    digits = re.sub(r"[^0-9,.]", "", text).replace(",", ".")
    if digits.count(".") > 1:
        digits = digits.replace(".", "", digits.count(".") - 1)
    amount = float(digits) if digits else 0.0
    return -amount if negative else amount


def _date(value: str) -> datetime | None:
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d %I:%M %p", "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M", "%d/%m/%Y %I:%M %p"):
        try:
            return datetime.strptime(text, fmt)  # heure locale du véhicule (Paris)
        except ValueError:
            continue
    return None


def _int(value: str) -> int | None:
    digits = re.sub(r"[^0-9]", "", str(value or ""))
    return int(digits) if digits else None


def plate_of(vehicle: str) -> str:
    """« Hermann's Renault (FR #FS557HR) » → « FS557HR »."""
    m = re.search(r"#\s*([A-Za-z0-9-]+)\s*\)?\s*$", str(vehicle or ""))
    return m.group(1) if m else ""


def fee_rates(org: Organization) -> tuple[float, float]:
    """(part prélevée par Turo sur le prix de la location, %, TVA sur cette part, %)."""
    def rate(key, default):
        try:
            return float(str(settings.get(org, key)).replace(",", ".").strip() or default)
        except ValueError:
            return default
    return rate("turo_fee_rate", 0.0), rate("turo_fee_vat_rate", 20.0)


def amounts(org: Organization, payout: float, extras_ttc: float, deductions: float) -> getaround_money.Amounts:
    fee_rate, fee_vat = fee_rates(org)
    vat = getaround_money.rates(org)[1]  # TVA sur vos locations (même réglage que Getaround)
    net = payout - extras_ttc + deductions  # part du virement qui rémunère la location
    gross = round(net / (1 - fee_rate / 100), 2) if fee_rate < 100 else net
    fee = round(gross - net, 2)
    return getaround_money.Amounts(gross_ttc=gross, vat_rate=vat, ht=gross / (1 + vat / 100), fee_ttc=fee,
                                   fee_ht=round(fee / (1 + fee_vat / 100), 2), deductions=round(deductions, 2),
                                   payout=round(payout, 2))


def parse(text: str) -> list[dict]:
    text = (text or "").lstrip("﻿").strip()
    if not text:
        raise ImportDataError("Choisissez le fichier CSV exporté depuis Turo, ou collez son contenu.")
    sample = text.splitlines()[0]
    delimiter = ";" if sample.count(";") > sample.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    headers = {_key(h): h for h in (reader.fieldnames or [])}
    missing = [c for c in REQUIRED if _key(c) not in headers]
    if missing:
        raise ImportDataError("Ce fichier ne ressemble pas à l'export Turo des revenus des voyages : colonne(s) "
                              "manquante(s) : " + ", ".join(f"« {c} »" for c in missing) + ".")
    return [{_key(k): (v or "").strip() for k, v in line.items() if k} for line in reader
            if any((v or "").strip() for v in line.values() if isinstance(v, str))]


def plan(db: Session, org: Organization, text: str) -> list[Row]:
    vehicles = {normalize_plate(v.plate): v for v in db.query(Vehicle).filter_by(org_id=org.id)}
    rows, seen = [], set()
    for i, line in enumerate(parse(text), start=1):
        get = lambda name: line.get(_key(name), "")  # noqa: E731
        row = Row(index=i)
        rows.append(row)
        row.getaround_id = get("Numéro de réservation")
        row.plate = plate_of(get("Véhicule"))
        statut = _plain(get("Statut du voyage"))
        if not row.getaround_id:
            row.reasons.append("Numéro de réservation absent.")
        elif row.getaround_id in seen:
            row.reasons.append(f"Réservation {row.getaround_id} présente plusieurs fois : seule la première ligne compte.")
        row.vehicle = vehicles.get(normalize_plate(row.plate)) if row.plate else None
        if not row.vehicle:
            row.reasons.append(f"Véhicule « {get('Véhicule')} » : aucune immatriculation SharedFleet ne correspond"
                               + (f" à {row.plate}." if row.plate else "."))
        row.starts_at, row.ends_at = _date(get("Début du voyage")), _date(get("Fin du voyage"))
        if not row.starts_at or not row.ends_at:
            row.reasons.append("Dates de début ou de fin illisibles.")
        elif row.ends_at <= row.starts_at:
            row.reasons.append("La fin doit être postérieure au début.")
        row.cancelled = "annul" in statut
        row.renter = get("Invité")[:200]
        row.km = _int(get("Distance parcourue"))
        row.values = {"odo_start": _int(get("Relevé du compteur à la prise en charge")),
                      "odo_end": _int(get("Relevé du compteur au retour"))}
        payout = _money(get("Total des revenus"))
        extras, deductions = [], 0.0
        for column, kind in EXTRA_COLUMNS.items():
            amount = _money(get(column))
            if amount > 0:
                extras.append((kind, f"{column} (Turo)", round(amount, 2), extra_revenue.vat_for(org, kind)))
            elif amount < 0:
                deductions -= amount
        row.extras = sorted(extras)
        if row.reasons:
            continue
        seen.add(row.getaround_id)
        row.booking = db.query(Booking).filter_by(org_id=org.id, source=SOURCE, external_id=row.getaround_id).first()
        if row.cancelled and payout:
            row.reasons_extra = f"Annulé avec {payout:.2f} € versés par Turo : non compté dans le chiffre d'affaires."
        if not row.cancelled:
            row.amounts = amounts(org, payout, sum(e[2] for e in extras), deductions)
            row.price, row.payout, row.deductions = row.amounts.ht, payout, deductions
        _decide(row)
        if row.booking and not row.cancelled and row.action == "unchanged" and _missing_inspections(row):
            row.action, row.reasons = "update", ["relevés du compteur"]
        if getattr(row, "reasons_extra", ""):
            row.reasons.append(row.reasons_extra)
        if row.action == "create":
            row.reasons = [f"Nouveau voyage Turo sur {row.vehicle.name}."]
    return rows


def _missing_inspections(row: Row) -> bool:
    return any(value is not None and not row.booking.inspection(kind)
               for kind, value in (("checkin", row.values.get("odo_start")), ("checkout", row.values.get("odo_end"))))


def apply(db: Session, org: Organization, rows: list[Row]) -> None:
    _apply_rows(db, org, rows, source=SOURCE)
    for row in rows:
        if row.action in ("error", "cancel") or not row.booking or row.cancelled:
            continue
        for kind, value, when in (("checkin", row.values.get("odo_start"), row.starts_at),
                                  ("checkout", row.values.get("odo_end"), row.ends_at)):
            if value is not None and not row.booking.inspection(kind):
                row.booking.inspections.append(Inspection(kind=kind, mileage=value, notes="Relevé Turo (export CSV)",
                                                          created_at=when))
    db.commit()
    # Voyages à venir : créneau fermé sur Getaround tout de suite (annulés : rouvert). En cas d'échec, la
    # synchronisation réessaie toutes les 5 minutes.
    touched = [r.booking for r in rows if r.booking and r.action in ("create", "update", "cancel", "unchanged")]
    getaround.sync_calendar(db, org, touched)
