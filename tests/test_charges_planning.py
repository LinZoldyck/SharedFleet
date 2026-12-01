"""Charges fixes détaillées par véhicule, planning navigable, parts en % dans le pilotage."""
from datetime import date, datetime, timedelta

import pytest

from app.models import Booking, Organization, Vehicle, VehicleCost
from app.services import dashboard, fixed_costs
from app.timeutil import now

from .conftest import new_client


def add_cost(client, vehicle, category, amount, period="month", **extra):
    return client.post(f"/vehicules/{vehicle.id}/charges", data={"category": category, "amount": amount, "period": period, **extra})


# --- 1. charges fixes détaillées ---
def test_list_of_types_covers_the_main_charges():
    for t in ("Assurance du véhicule", "Place de parking / box", "Provision pour réparations", "Nettoyage / lavage (forfait)",
              "Loyer de location longue durée (LLD)", "Boîtier d'ouverture connecté (Getaround Connect…)", "Contrôle technique",
              "Autre charge fixe"):
        assert t in fixed_costs.ALL_TYPES
    assert len(fixed_costs.ALL_TYPES) == len(set(fixed_costs.ALL_TYPES)) >= 20


def test_add_edit_delete_fixed_costs(client, fleet, db):
    vehicle, _ = fleet
    vehicle.monthly_cost = 0
    db.commit()
    add_cost(client, vehicle, "Assurance du véhicule", "1 200", "year", label="AXA flotte")
    add_cost(client, vehicle, "Place de parking / box", "90")
    add_cost(client, vehicle, "Contrôle technique", "75,60", "year")
    db.refresh(vehicle)
    costs = {c.category: c for c in vehicle.costs}
    assert (costs["Assurance du véhicule"].monthly, costs["Place de parking / box"].monthly) == (100, 90)
    assert vehicle.fixed_monthly == round(100 + 90 + 6.3, 2)
    page = client.get(f"/vehicules/{vehicle.id}").text
    assert "AXA flotte" in page and "196,30 €" in page
    assert "196,30 €" in client.get("/vehicules").text
    c = costs["Place de parking / box"]
    client.post(f"/vehicules/{vehicle.id}/charges/{c.id}", data={"category": c.category, "amount": "270", "period": "quarter",
                                                                 "label": "Box n° 12"})
    db.refresh(c)
    assert (c.amount, c.period, c.monthly, c.label) == (270, "quarter", 90, "Box n° 12")
    client.post(f"/vehicules/{vehicle.id}/charges/{c.id}/supprimer")
    db.expire_all()
    assert db.query(VehicleCost).count() == 2


@pytest.mark.parametrize("data,message", [
    ({"category": "Inventée", "amount": "10", "period": "month"}, "Type ou périodicité inconnu"),
    ({"category": "Assurance du véhicule", "amount": "-5", "period": "month"}, "montant positif"),
    ({"category": "Assurance du véhicule", "amount": "10", "period": "month", "starts_on": "2026-06-01", "ends_on": "2026-01-01"},
     "fin doit être après"),
])
def test_invalid_costs_are_refused(client, fleet, db, data, message):
    vehicle, _ = fleet
    client.post(f"/vehicules/{vehicle.id}/charges", data=data)
    assert message in client.get(f"/vehicules/{vehicle.id}").text and db.query(VehicleCost).count() == 0


def test_costs_permissions_and_isolation(client, fleet, db):
    vehicle, _ = fleet
    add_cost(client, vehicle, "Assurance du véhicule", "100")
    cost = db.query(VehicleCost).one()
    client.post("/utilisateurs", data={"name": "V", "email": "v@test.fr", "role": "viewer", "password": "motdepasse-solide"})
    viewer = new_client()
    viewer.post("/connexion", data={"email": "v@test.fr", "password": "motdepasse-solide"})
    assert add_cost(viewer, vehicle, "Autre charge fixe", "5").status_code == 403
    assert "Assurance du véhicule" in viewer.get(f"/vehicules/{vehicle.id}").text  # lecture seule : visible
    other = new_client()
    other.post("/inscription", data={"company": "Autre", "name": "Bob", "email": "bob@autre.fr", "password": "motdepasse-solide"})
    assert other.post(f"/vehicules/{vehicle.id}/charges/{cost.id}/supprimer").status_code == 404
    assert db.query(VehicleCost).count() == 1


def test_costs_are_prorated_on_the_days_they_run(fleet, db):
    vehicle, _ = fleet
    vehicle.created_at, vehicle.monthly_cost = datetime(2025, 1, 1), 0
    db.add_all([
        VehicleCost(org_id=vehicle.org_id, vehicle_id=vehicle.id, category="Assurance du véhicule", amount=1200, period="year"),
        VehicleCost(org_id=vehicle.org_id, vehicle_id=vehicle.id, category="Loyer de location longue durée (LLD)", amount=400,
                    period="month", ends_on=date(2026, 3, 15)),  # contrat terminé à la mi-mars
        VehicleCost(org_id=vehicle.org_id, vehicle_id=vehicle.id, category="Place de parking / box", amount=90,
                    period="month", starts_on=date(2026, 4, 1)),  # commence après la période
    ])
    db.commit()
    db.refresh(vehicle)
    march = fixed_costs.breakdown([vehicle], datetime(2026, 3, 1), datetime(2026, 4, 1))
    assert round(march["Assurance du véhicule"], 2) == round(100 * 31 / 30.4375, 2)
    assert round(march["Loyer de location longue durée (LLD)"], 2) == round(400 * 15 / 30.4375, 2)  # 1er → 15 inclus
    assert "Place de parking / box" not in march
    # l'ancien montant global non détaillé reste compté
    vehicle.monthly_cost = 50
    assert fixed_costs.LEGACY in fixed_costs.breakdown([vehicle], datetime(2026, 3, 1), datetime(2026, 4, 1))


def test_dashboard_breaks_fixed_costs_down_by_type(client, fleet, db):
    vehicle, _ = fleet
    vehicle.created_at, vehicle.monthly_cost = now() - timedelta(days=400), 0
    db.commit()
    add_cost(client, vehicle, "Assurance du véhicule", "120")
    add_cost(client, vehicle, "Place de parking / box", "60")
    d = dashboard.compute(db, vehicle.org_id, "precedent")
    assert set(d["costs_by_category"]) == {"Assurance du véhicule (fixe)", "Place de parking / box (fixe)"}
    assert round(d["fixed_costs"], 2) == round(sum(d["costs_by_category"].values()), 2) > 0
    assert "Assurance du véhicule (fixe)" in client.get("/?p=precedent").text


# --- 2. planning navigable ---
def test_planning_can_go_back_in_time(client, fleet, db):
    vehicle, customer = fleet
    start = (now() - timedelta(days=20)).replace(hour=9, minute=0, second=0)
    client.post("/locations", data={"vehicle_id": vehicle.id, "customer_id": customer.id, "historical": "on",
                                    "starts_at": start.isoformat(timespec="minutes"),
                                    "ends_at": (start + timedelta(hours=30)).isoformat(timespec="minutes")})
    b = db.query(Booking).one()
    bar = f'data-tip="{b.reference}&#10;'  # barre de la location dans le bandeau de disponibilité
    assert bar not in client.get("/locations").text
    first = (now() - timedelta(days=22)).date()
    page = client.get(f"/locations?f=toutes&debut={first}").text
    assert bar in page and f"Disponibilité du {first:%d/%m/%Y}" in page
    assert f"debut={first - timedelta(days=14)}" in page and f"debut={first + timedelta(days=14)}" in page
    assert 'class="nowline"' not in page  # aujourd'hui hors de la fenêtre : pas de trait « maintenant »
    assert f"/locations?f=direct&amp;debut={first}" in page  # les onglets de la liste gardent la période affichée
    assert 'class="nowline"' in client.get("/locations").text
    assert "Disponibilité du " + now().strftime("%d/%m/%Y") in client.get("/locations?debut=n-importe-quoi").text


# --- 3. parts en % dans le pilotage ---
def test_vehicle_shares_of_fleet_totals(client, fleet, db):
    vehicle, customer = fleet
    other = Vehicle(org_id=vehicle.org_id, name="Trafic", plate="CD-456-EF", daily_rate=50, created_at=vehicle.created_at)
    db.add(other)
    db.commit()
    start = now() - timedelta(hours=30)
    for v, price in ((vehicle, 300), (other, 100)):
        db.add(Booking(org_id=v.org_id, vehicle_id=v.id, customer_id=customer.id, source="direct", historical=True,
                       starts_at=start, ends_at=start + timedelta(hours=5), price_ht=price, vat_rate=20))
    db.commit()
    d = dashboard.compute(db, vehicle.org_id, "annee")
    shares = {x["vehicle"].name: x["share"] for x in d["per_vehicle"]}
    assert (round(shares["Master"]["revenue"]), round(shares["Trafic"]["revenue"])) == (75, 25)
    assert round(sum(s["revenue"] for s in shares.values())) == 100
    assert d["fleet"]["revenue"] == 400 and d["fleet"]["margin_rate"] is not None
    page = client.get("/?p=annee").text
    assert "75 %" in page and "25 %" in page and "Total flotte" in page and "du CA" in page
    assert dashboard.share(10, 0) is None and dashboard.share(-5, -10) is None  # pas de % sur un total nul ou négatif
