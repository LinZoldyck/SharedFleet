"""Revenus complémentaires d'une location : frais facturés au locataire en plus du prix de la location.

Montants TTC (facturés à un particulier). Chaque type a son taux de TVA par défaut, réglable dans Réglages → Revenus
complémentaires après avis du comptable ; le taux est figé sur chaque ligne et reste modifiable ligne par ligne.
"""
from ..models import Organization
from . import settings

# clé : (libellé, taux de TVA par défaut en %, remarque affichée dans les réglages)
KINDS: dict[str, tuple[str, float, str]] = {
    "retard": ("Frais de retard", 20.0, "Complément de prix de la location : en général soumis à TVA."),
    "forfait_km": ("Forfait kilométrique", 20.0, "Kilomètres achetés à la réservation : complément de prix, soumis à TVA."),
    "km_supplementaires": ("Kilomètres supplémentaires", 20.0, "Complément de prix : soumis à TVA."),
    "carburant": ("Carburant / remise à niveau", 20.0, "Refacturation de carburant et frais de remise à niveau."),
    "gestion_amende": ("Frais de gestion d'une contravention", 20.0, "Vos frais de traitement : soumis à TVA."),
    "refacturation_amende": ("Refacturation d'amende / FPS (débours)", 0.0,
                             "Montant de l'amende lui-même : débours, hors TVA s'il est refacturé à l'identique."),
    "nettoyage": ("Frais de nettoyage", 20.0, "Complément de prix : soumis à TVA."),
    "dommages": ("Dommages / franchise", 0.0, "Indemnité réparant un préjudice : souvent hors champ de la TVA."),
    "assurance": ("Reversement d'assurance", 0.0,
                  "Part d'assurance payée par le locataire et reversée par Getaround : opération d'assurance, en "
                  "général exonérée de TVA (à confirmer avec votre comptable)."),
    "autre": ("Autre revenu complémentaire", 20.0, ""),
}
SETTING = "extra_vat_{}"


def label(kind: str) -> str:
    return KINDS.get(kind, (kind,))[0]


def vat_for(org: Organization, kind: str) -> float:
    default = KINDS.get(kind, ("", 20.0))[1]
    raw = str(settings.get(org, SETTING.format(kind)) or "").replace(",", ".").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def setting_defaults() -> dict[str, str]:
    return {SETTING.format(kind): ("%g" % rate) for kind, (_, rate, _) in KINDS.items()}
