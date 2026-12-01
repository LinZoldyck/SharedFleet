"""Charges fixes des véhicules : types proposés et calcul au prorata d'une période."""
from datetime import date, datetime, timedelta

from ..models import Vehicle

# Types de charges fixes d'une activité de location d'utilitaires en autopartage, regroupés pour la saisie.
# Les dépenses ponctuelles (plein, réparation après sinistre…) restent dans « Coûts ».
TYPES: dict[str, list[str]] = {
    "Financement du véhicule": [
        "Loyer de location longue durée (LLD)",
        "Loyer LOA / crédit-bail",
        "Mensualité de crédit",
        "Amortissement (véhicule acheté)",
    ],
    "Assurance et protection": [
        "Assurance du véhicule",
        "Assurance perte financière / GAP",
        "Assistance et dépannage",
        "Garantie constructeur prolongée",
    ],
    "Stationnement": [
        "Place de parking / box",
        "Abonnement de stationnement résidentiel",
    ],
    "Équipement connecté et plateformes": [
        "Boîtier d'ouverture connecté (Getaround Connect…)",
        "Traceur GPS / télématique",
        "Abonnement plateforme ou logiciel",
        "Boîte à clés / cadenas",
    ],
    "Entretien et usure (forfaits ou provisions)": [
        "Contrat d'entretien / maintenance",
        "Provision pour réparations",
        "Pneumatiques (provision ou forfait)",
        "Nettoyage / lavage (forfait)",
        "Contrôle technique",
    ],
    "Taxes et administratif": [
        "Carte grise (amortie)",
        "Taxes et vignettes (Crit'Air, taxe annuelle…)",
        "Abonnement télépéage",
        "Part des frais généraux (comptable, banque…)",
    ],
    "Équipement et divers": [
        "Équipement de chargement (sangles, diable, couvertures)",
        "Kit de sécurité / extincteur",
        "Autre charge fixe",
    ],
}
ALL_TYPES = [t for group in TYPES.values() for t in group]
PERIODS = {"month": "par mois", "quarter": "par trimestre", "year": "par an"}
LEGACY = "Coûts fixes non détaillés"
DAYS_PER_MONTH = 30.4375


def _day(d) -> datetime:
    return datetime.combine(d, datetime.min.time())


def breakdown(vehicles: list[Vehicle], start: datetime, end: datetime) -> dict[str, float]:
    """Charges fixes de la période [start, end[ par type, au prorata des jours où chaque charge court."""
    totals: dict[str, float] = {}
    for v in vehicles:
        added = _day(v.created_at.date())
        lines = [(c.category, c.monthly, _day(c.starts_on) if c.starts_on else added,
                  _day(c.ends_on) + timedelta(days=1) if c.ends_on else None) for c in v.costs]
        if v.monthly_cost:
            lines.append((LEGACY, v.monthly_cost, added, None))
        for category, monthly, begins, stops in lines:
            a, b = max(start, begins), min(end, stops) if stops else end
            days = max(0.0, (b - a).total_seconds() / 86400)
            if days:
                totals[category] = totals.get(category, 0.0) + monthly * days / DAYS_PER_MONTH
    return totals


def total(vehicles: list[Vehicle], start: datetime, end: datetime) -> float:
    return sum(breakdown(vehicles, start, end).values())


def parse_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None
