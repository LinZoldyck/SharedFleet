"""Les montants d'une location Getaround, du point de vue comptable du propriétaire.

Getaround affiche des prix TTC. Pour une location :
  - chiffre d'affaires   = prix de la location, AVANT frais de service : TTC = HT + TVA collectée ;
  - frais de service     = prestation de mise en relation facturée par Getaround : une CHARGE, avec TVA déductible ;
  - retenues             = ajustements déduits du virement (carburant, frais…), comptés comme une charge ;
  - virement             = prix TTC − frais de service TTC − retenues : ce qui arrive réellement sur le compte.

Exemple (frais 10 %, TVA 20 %) : location 120 € TTC → CA 100 € HT + 20 € TVA ; frais 12 € TTC = 10 € HT + 2 € TVA
déductible ; virement 108 €. Marge = 100 − 10 = 90 € HT ; TVA à reverser = 20 − 2 = 18 €.

Les taux se règlent dans Réglages → Getaround. Ils sont figés sur chaque location au moment de l'import.
"""
import logging
from dataclasses import dataclass

from sqlalchemy.orm import Session

from ..models import Booking, Organization
from . import settings

log = logging.getLogger("sharedfleet.getaround")


@dataclass
class Amounts:
    gross_ttc: float   # prix de la location TTC (base du chiffre d'affaires)
    vat_rate: float    # TVA sur la location, en %
    ht: float          # chiffre d'affaires HT
    fee_ttc: float     # frais de service Getaround TTC
    fee_ht: float      # frais de service Getaround HT
    deductions: float  # retenues / ajustements
    payout: float      # virement net


def _rate(org: Organization, key: str, default: float) -> float:
    try:
        value = float(str(settings.get(org, key)).replace(",", ".").strip() or default)
    except ValueError:
        return default
    return value


def rates(org: Organization) -> tuple[float, float, float]:
    """(taux des frais de service %, TVA sur les locations %, TVA sur les frais de service %)"""
    return (_rate(org, "getaround_fee_rate", 10.0), _rate(org, "getaround_vat_rate", 20.0),
            _rate(org, "getaround_fee_vat_rate", 20.0))


def compute(org: Organization, payout: float | None = None, gross_ttc: float | None = None,
            fee_ttc: float | None = None, deductions: float = 0.0, extras_ttc: float = 0.0) -> Amounts:
    """Reconstitue tous les montants à partir de ce qui est connu (au moins le virement ou le prix TTC).

    Priorité aux montants réels : prix TTC et frais de service fournis tels quels ; à défaut, ils sont déduits du
    virement avec le taux de frais réglé.
    """
    fee_rate, vat, fee_vat = rates(org)
    deductions = deductions or 0.0
    # Revenus complémentaires (frais de retard…) versés dans le même virement : ils ne font pas partie du prix de la
    # location, on les retire du virement avant de reconstituer ce prix.
    extras = (extras_ttc or 0.0) if settings.get(org, "getaround_extras_in_payout") else 0.0
    if gross_ttc is None:
        if payout is None:
            raise ValueError("Il faut au moins le virement ou le prix TTC.")
        if fee_ttc is not None:
            gross_ttc = payout - extras + deductions + fee_ttc
        else:
            gross_ttc = (payout - extras + deductions) / (1 - fee_rate / 100)
    if fee_ttc is None:
        fee_ttc = gross_ttc - deductions - (payout - extras) if payout is not None else gross_ttc * fee_rate / 100
    if payout is None:
        payout = gross_ttc - fee_ttc - deductions + extras
    gross_ttc, fee_ttc = round(gross_ttc, 2), round(fee_ttc, 2)
    # Le TTC fait foi (prix fixé sur Getaround) : le HT est gardé sans arrondi, pour que HT × (1 + TVA) redonne
    # exactement le TTC ; il n'est arrondi qu'à l'affichage.
    return Amounts(gross_ttc=gross_ttc, vat_rate=vat, ht=gross_ttc / (1 + vat / 100),
                   fee_ttc=fee_ttc, fee_ht=fee_ttc / (1 + fee_vat / 100),
                   deductions=round(deductions, 2), payout=round(payout, 2))


def apply(booking: Booking, a: Amounts) -> None:
    booking.price_ht, booking.vat_rate = a.ht, a.vat_rate
    booking.platform_fee, booking.platform_fee_ht = a.fee_ttc, a.fee_ht
    booking.deductions = a.deductions or None
    booking.payout = a.payout


def of(booking: Booking) -> Amounts:
    """Montants enregistrés d'une location Getaround."""
    return Amounts(gross_ttc=booking.price_ttc, vat_rate=booking.vat_rate, ht=booking.price_ht,
                   fee_ttc=booking.platform_fee or 0.0, fee_ht=booking.platform_fee_ht or 0.0,
                   deductions=booking.deductions or 0.0, payout=booking.payout if booking.payout is not None else 0.0)


def migrate_existing(db: Session) -> int:
    """Une seule fois : les locations Getaround enregistrées avant ce modèle avaient pour « revenu » le virement net,
    sans TVA. On reconstitue prix TTC, CA HT et frais de service ; l'ancien montant est conservé comme virement."""
    count = 0
    for org in db.query(Organization):
        for b in db.query(Booking).filter(Booking.org_id == org.id, Booking.source == "getaround",
                                          Booking.payout.is_(None)):
            apply(b, compute(org, payout=b.price_ht, deductions=b.deductions or 0.0))
            count += 1
    if count:
        db.commit()
        log.warning("%s location(s) Getaround converties : CA = prix TTC avant frais de service, virement conservé.", count)
    return count
