"""Import manuel des locations Getaround (en attendant que la synchro par l'API fonctionne).

Un agent recopie les locations de l'espace propriétaire Getaround dans un tableau JSON. Chaque ligne devient une
location `source = "getaround"`, exactement comme celles de la synchro API (même clé : `external_id` = id Getaround),
pour que la future synchro les reconnaisse au lieu de créer des doublons.

Ce n'est PAS le circuit des locations directes : aucun client exigé, aucun contrat, aucun code d'accès (SMS / e-mail),
aucun blocage du calendrier Getaround, aucune facture.
"""
import json
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import datetime

from sqlalchemy.orm import Session

from ..models import Booking, BookingCharge, Organization, Vehicle
from ..timeutil import now, to_local
from . import extra_revenue, getaround_money, settings
from .getaround import normalize_plate, status_for

RENTER_PREFIX, KM_PREFIX = "Locataire : ", "Km parcourus : "
MAX_ROWS = 500
ACTIONS = {"create": ("Créer", "green"), "update": ("Mettre à jour", "blue"), "unchanged": ("Inchangée", "gray"),
           "cancel": ("Annuler", "amber"), "error": ("Erreur", "red")}


class ImportDataError(ValueError):
    """Erreur qui empêche de lire le JSON dans son ensemble."""


@dataclass
class Row:
    index: int  # numéro de ligne dans le tableau (à partir de 1)
    getaround_id: str = ""
    plate: str = ""
    vehicle: Vehicle | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    price: float | None = None
    deductions: float | None = None
    payout: float | None = None        # « montant » : virement net reçu de Getaround
    gross_ttc: float | None = None     # « prix_ttc » : prix de la location TTC, s'il est connu
    fee_ttc: float | None = None       # « frais_service » : frais de service TTC, s'ils sont connus
    amounts: object = None             # montants reconstitués (services/getaround_money.Amounts)
    extras: list | None = None         # « revenus_complementaires » : [(type, libellé, TTC, TVA)] ; None = absent
    km: int | None = None
    renter: str = ""
    cancelled: bool = False
    action: str = "error"
    reasons: list[str] = field(default_factory=list)
    booking: Booking | None = None
    values: dict = field(default_factory=dict)  # import des locations directes : champs à écrire

    @property
    def label(self):
        return ACTIONS[self.action]


def _plain(text: str) -> str:
    return unicodedata.normalize("NFD", str(text)).encode("ascii", "ignore").decode().strip().lower()


def _number(value, name: str, row: Row, integer: bool = False, negative: bool = False):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        row.reasons.append(f"« {name} » doit être un nombre.")
        return None
    try:
        number = float(str(value).replace(",", ".").replace(" ", "")) if isinstance(value, str) else float(value)
    except ValueError:
        row.reasons.append(f"« {name} » doit être un nombre (reçu : {value!r}).")
        return None
    if number < 0 and not negative:
        row.reasons.append(f"« {name} » ne peut pas être négatif.")
        return None
    if integer and number != int(number):
        row.reasons.append(f"« {name} » doit être un nombre entier.")
        return None
    return int(number) if integer else round(number, 2)


def _date(value, name: str, row: Row) -> datetime | None:
    if not value:
        return None
    try:
        return to_local(str(value).strip())  # sans décalage : heure de Paris ; avec décalage : converti
    except ValueError:
        row.reasons.append(f"« {name} » n'est pas une date valide (format attendu : 2026-11-27T12:00, reçu : {value!r}).")
        return None


def parse(text: str) -> list:
    if not text.strip():
        raise ImportDataError("Collez un tableau JSON de locations.")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ImportDataError(f"JSON invalide, ligne {exc.lineno} colonne {exc.colno} : {exc.msg}. "
                           "(Les commentaires // ne sont pas autorisés en JSON.)") from None
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        raise ImportDataError("Le JSON doit être un tableau [ … ] de locations.")
    if not data:
        raise ImportDataError("Le tableau est vide.")
    if len(data) > MAX_ROWS:
        raise ImportDataError(f"Trop de lignes ({len(data)}) : {MAX_ROWS} au maximum par import.")
    return data


def _extras(org: Organization, value, row: Row) -> list | None:
    """Lit « revenus_complementaires » : [{"type": "retard", "montant": 25, "libelle": "…", "tva": 20}, …]."""
    if not isinstance(value, list):
        row.reasons.append("« revenus_complementaires » doit être une liste [ … ].")
        return None
    out = []
    for n, item in enumerate(value, start=1):
        where = f"revenus_complementaires n° {n}"
        if not isinstance(item, dict):
            row.reasons.append(f"{where} : un objet {{ … }} est attendu.")
            continue
        kind = _plain(item.get("type") or "").replace(" ", "_").replace("-", "_")
        if kind not in extra_revenue.KINDS:
            row.reasons.append(f"{where} : type « {item.get('type')} » inconnu. Types possibles : "
                               + ", ".join(extra_revenue.KINDS) + ".")
            continue
        amount = _number(item.get("montant"), f"{where} montant", row)
        if amount is None:
            if not any(where in r for r in row.reasons):
                row.reasons.append(f"{where} : « montant » (TTC) est obligatoire.")
            continue
        vat = _number(item.get("tva"), f"{where} tva", row)
        label = str(item.get("libelle") or "").strip()[:200]
        out.append((kind, label, amount, extra_revenue.vat_for(org, kind) if vat is None else vat))
    return sorted(out)


def _existing_extras(b: Booking) -> list:
    return sorted((c.kind, c.label, c.amount_ttc, c.vat_rate) for c in b.charges if c.source == "import")


def _notes(existing: str, renter: str, km: int | None) -> str:
    """Remplace les lignes gérées par l'import (locataire, km) en conservant toute autre note."""
    kept = [line for line in (existing or "").splitlines() if not line.startswith((RENTER_PREFIX, KM_PREFIX))]
    if renter:
        kept.append(RENTER_PREFIX + renter)
    if km is not None:
        kept.append(f"{KM_PREFIX}{km}")
    return "\n".join(kept)


def plan(db: Session, org: Organization, text: str) -> list[Row]:
    """Analyse le JSON et calcule, sans rien écrire, l'action prévue pour chaque ligne."""
    vehicles = {normalize_plate(v.plate): v for v in db.query(Vehicle).filter_by(org_id=org.id)}
    with_insurance = bool(settings.get(org, "getaround_include_insurance"))
    rows, seen = [], set()
    for i, item in enumerate(parse(text), start=1):
        row = Row(index=i)
        rows.append(row)
        if not isinstance(item, dict):
            row.reasons.append("La ligne doit être un objet { … }.")
            continue
        row.getaround_id = str(item.get("getaround_id") or "").strip()
        row.plate = str(item.get("plaque") or "").strip()
        statut = _plain(item.get("statut") or "")
        if not row.getaround_id:
            row.reasons.append("« getaround_id » est obligatoire.")
        elif row.getaround_id in seen:
            row.reasons.append(f"getaround_id {row.getaround_id} présent plusieurs fois dans le tableau : seule la première ligne est prise en compte.")
        # Location déjà connue : mise à jour partielle possible (plaque, dates et montant omis = valeurs enregistrées),
        # par exemple pour n'ajouter que les frais facturés après coup sur une location passée.
        known = (db.query(Booking).filter_by(org_id=org.id, source="getaround", external_id=row.getaround_id).first()
                 if row.getaround_id and row.getaround_id not in seen else None)
        if not row.plate and known:
            row.vehicle, row.plate = known.vehicle, known.vehicle.plate
        elif not row.plate:
            row.reasons.append("« plaque » est obligatoire.")
        else:
            row.vehicle = vehicles.get(normalize_plate(row.plate))
            if not row.vehicle:
                row.reasons.append(f"Plaque {row.plate} inconnue : aucun véhicule SharedFleet avec cette immatriculation.")
        if statut not in ("confirmee", "annulee"):
            row.reasons.append(f"« statut » doit valoir \"confirmee\" ou \"annulee\" (reçu : {item.get('statut')!r}).")
        row.cancelled = statut == "annulee"
        row.starts_at, row.ends_at = _date(item.get("debut"), "debut", row), _date(item.get("fin"), "fin", row)
        if known and not item.get("debut") and not item.get("fin"):
            row.starts_at, row.ends_at = known.starts_at, known.ends_at
        # Montant = revenu NET réellement versé par Getaround : il peut être nul ou négatif (carburant retenu…)
        # « montant » = virement net reçu de Getaround (peut être nul ou négatif). Le chiffre d'affaires est
        # reconstitué à partir de lui (voir getaround_money), sauf si « prix_ttc » / « frais_service » sont fournis.
        amount = _number(item.get("montant"), "montant", row, negative=True)
        row.deductions = _number(item.get("retenues"), "retenues", row)
        row.gross_ttc = _number(item.get("prix_ttc"), "prix_ttc", row)
        row.fee_ttc = _number(item.get("frais_service"), "frais_service", row)
        if "revenus_complementaires" in item:
            row.extras = _extras(org, item.get("revenus_complementaires"), row)
        insurance = _number(item.get("assurance"), "assurance", row)
        row.km = _number(item.get("km"), "km", row, integer=True)
        row.renter = str(item.get("locataire") or "").strip()[:200]
        # Ni « montant » ni « prix_ttc » sur une location connue : prix et frais de service enregistrés conservés,
        # le virement est recalculé (il inclut les revenus complémentaires si l'option est cochée).
        keep_price = bool(known and not row.cancelled and amount is None and row.gross_ttc is None
                          and item.get("montant") is None and item.get("prix_ttc") is None)
        if keep_price:
            row.gross_ttc = round(known.price_ttc, 2)
            if row.fee_ttc is None and known.platform_fee is not None:
                row.fee_ttc = known.platform_fee
        if not row.cancelled:
            for key, value in (("debut", row.starts_at), ("fin", row.ends_at),
                               ("montant", amount if row.gross_ttc is None else row.gross_ttc)):
                if value is None and not any(f"« {key} »" in r for r in row.reasons):
                    row.reasons.append(f"« {key} » est obligatoire pour une location confirmée.")
        if row.starts_at and row.ends_at and row.ends_at <= row.starts_at:
            row.reasons.append("« fin » doit être postérieure à « debut ».")
        if amount is not None:
            row.payout = round(amount, 2)
        # Même règle que la synchro API : assurance = revenu complémentaire « Reversement d'assurance », seulement si
        # l'option est cochée et pour les locations qui commencent après l'activation du reversement. « montant » ne la
        # contient pas : elle s'ajoute au virement sans changer le prix de la location.
        since = str(settings.get(org, "getaround_insurance_since") or "").strip()
        ins_line = (("assurance", f"{extra_revenue.label('assurance')} (import)", round(insurance, 2),
                     extra_revenue.vat_for(org, "assurance"))
                    if with_insurance and insurance and row.starts_at and f"{row.starts_at:%Y-%m-%d}" >= since else None)
        if row.reasons:
            continue  # ligne en erreur : rien ne sera créé ni modifié
        seen.add(row.getaround_id)
        row.booking = db.query(Booking).filter_by(org_id=org.id, source="getaround", external_id=row.getaround_id).first()
        invoiced = bool(row.booking and row.booking.getaround_invoices and not row.cancelled)
        if invoiced:
            # Montants réels lus dans les factures Getaround (API) : l'import ne les modifie pas (ni prix, ni frais, ni
            # revenus complémentaires) ; dates, véhicule, locataire et km restent mis à jour.
            row.amounts, row.extras = getaround_money.of(row.booking), None
            row.price = row.amounts.ht
        elif not row.cancelled:
            # retenues absentes au réimport : on garde celles déjà connues (sinon le prix reconstitué changerait)
            deductions = row.deductions if row.deductions is not None else (row.booking.deductions if row.booking else None)
            # revenus complémentaires absents au réimport : on garde ceux déjà importés
            extras = row.extras if row.extras is not None else (_existing_extras(row.booking) if row.booking else [])
            if ins_line:
                extras = row.extras = [e for e in extras if e[0] != "assurance"] + [ins_line]
            insurance_ttc = sum(e[2] for e in extras if e[0] == "assurance")
            row.amounts = getaround_money.compute(org, payout=row.payout, gross_ttc=row.gross_ttc, fee_ttc=row.fee_ttc,
                                                  deductions=deductions or 0.0,
                                                  extras_ttc=sum(e[2] for e in extras if e[0] != "assurance"))
            if insurance_ttc:
                row.amounts = replace(row.amounts, payout=round(row.amounts.payout + insurance_ttc, 2))
            row.price = row.amounts.ht
            if row.amounts.fee_ttc < 0 or row.amounts.gross_ttc < 0:
                row.reasons.append("Montants incohérents : avec ce virement, ces retenues et ce prix, les frais de service "
                                   "ou le prix seraient négatifs. Vérifiez « montant », « retenues » et « prix_ttc ».")
                row.action = "error"
                continue
        _decide(row)
        if invoiced:
            row.reasons.append("Montants repris des factures Getaround (API) : ceux de l'import sont ignorés.")
    return rows


def _decide(row: Row) -> None:
    b = row.booking
    if row.cancelled:
        if not b:
            row.action, row.reasons = "unchanged", ["Location annulée inconnue de SharedFleet : rien à créer."]
        elif b.status == "cancelled":
            row.action, row.reasons = "unchanged", ["Déjà annulée."]
        else:
            row.action, row.reasons = "cancel", ["Marquée annulée (conservée dans l'historique)."]
        return
    if not b:
        row.action, row.reasons = "create", [f"Nouvelle location sur {row.vehicle.name}."]
        return
    changes = []
    if b.vehicle_id != row.vehicle.id:
        changes.append(f"véhicule : {b.vehicle.name} → {row.vehicle.name}")
    if (b.starts_at, b.ends_at) != (row.starts_at, row.ends_at):
        changes.append(f"dates : {b.starts_at:%d/%m %Hh%M}–{b.ends_at:%d/%m %Hh%M} → {row.starts_at:%d/%m %Hh%M}–{row.ends_at:%d/%m %Hh%M}")
    a = row.amounts
    if b.payout != a.payout:
        changes.append(f"virement : {b.payout or 0:.2f} € → {a.payout:.2f} €")
    if round(b.price_ht, 2) != round(a.ht, 2) or b.vat_rate != a.vat_rate:
        changes.append(f"CA : {b.price_ht:.2f} € → {a.ht:.2f} € HT")
    if b.platform_fee != a.fee_ttc:
        changes.append(f"frais de service : {b.platform_fee or 0:.2f} € → {a.fee_ttc:.2f} € TTC")
    if (b.deductions or 0) != a.deductions:
        changes.append(f"retenues : {b.deductions or 0:.2f} € → {a.deductions:.2f} €")
    if row.extras is not None and _existing_extras(b) != sorted(row.extras):
        changes.append(f"revenus complémentaires : {b.imported_extras_ttc:.2f} € → {sum(e[2] for e in row.extras):.2f} € TTC")
    if b.notes != _notes(b.notes, row.renter or b.imported_renter, row.km if row.km is not None else b.imported_km):
        changes.append("locataire / km")
    if b.status == "cancelled":
        changes.append("réactivée (annulée auparavant)")
    elif b.status != status_for(row.starts_at, row.ends_at):
        changes.append("statut selon les dates")
    row.action, row.reasons = ("update", changes) if changes else ("unchanged", ["Déjà à jour."])


def apply(db: Session, org: Organization, rows: list[Row]) -> None:
    """Applique les lignes valides en une seule transaction. Les lignes en erreur sont ignorées."""
    for row in rows:
        if row.action in ("error", "unchanged"):
            continue
        b = row.booking
        if row.action == "cancel":
            b.status = "cancelled"
            continue
        if row.action == "create":
            b = row.booking = Booking(org_id=org.id, source="getaround", external_id=row.getaround_id, vat_rate=0,
                                      created_at=now())
            db.add(b)
        b.vehicle_id = row.vehicle.id
        b.starts_at, b.ends_at = row.starts_at, row.ends_at
        getaround_money.apply(b, row.amounts)
        if row.extras is not None:  # remplace les compléments importés ; ceux ajoutés à la main sont conservés
            for c in [c for c in b.charges if c.source == "import"]:
                b.charges.remove(c)
            for kind, label, ttc, vat in row.extras:
                b.charges.append(BookingCharge(org_id=org.id, kind=kind, label=label, amount_ttc=ttc, vat_rate=vat,
                                               source="import"))
        b.notes = _notes(b.notes, row.renter or b.imported_renter, row.km if row.km is not None else b.imported_km)
        b.status = status_for(row.starts_at, row.ends_at)  # une ligne « confirmee » réactive une location annulée
    db.commit()


def summary(rows: list[Row]) -> dict[str, int]:
    counts = {key: 0 for key in ACTIONS}
    for row in rows:
        counts[row.action] += 1
    return counts


EXAMPLE = """[
  {
    "getaround_id": "123456",
    "plaque": "ER-836-AN",
    "debut": "2026-11-27T12:00",
    "fin": "2026-11-28T22:00",
    "montant": 110.40,
    "retenues": 0,
    "revenus_complementaires": [
      {"type": "retard", "montant": 25.00, "libelle": "Retour 2 h en retard"}
    ],
    "km": 120,
    "locataire": "Wesilé T.",
    "statut": "confirmee"
  }
]"""
