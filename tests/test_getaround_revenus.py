"""Modèle de revenus Getaround : CA = prix TTC avant frais de service ; frais = charge avec TVA déductible ; virement."""
import json
from datetime import timedelta

import pytest

from app.models import Booking, Organization
from app.services import dashboard, getaround_money, settings
from app.timeutil import now


def org_(db):
    return db.query(Organization).one()


def gimport(client, rows, action="import"):
    return client.post("/locations/import-getaround", data={"payload": json.dumps(rows), "action": action}).text


def row(**kw):
    start = (now() - timedelta(days=3)).replace(hour=9, minute=0, second=0)
    return {"getaround_id": "1", "plaque": "AB123CD", "debut": start.strftime("%Y-%m-%dT%H:%M"),
            "fin": (start + timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M"), "statut": "confirmee", **kw}


def test_example_from_getaround_account_manager(client, db):
    """« pour une location facturée 120 € TTC : montant HT 100 €, TVA 20 € » ; frais de service 10 %."""
    a = getaround_money.compute(org_(db), gross_ttc=120)
    assert (round(a.ht, 2), a.fee_ttc, round(a.fee_ht, 2), a.payout) == (100.0, 12.0, 10.0, 108.0)
    b = getaround_money.compute(org_(db), payout=108)  # même location, vue depuis le virement
    assert (b.gross_ttc, round(b.ht, 2), b.fee_ttc) == (120.0, 100.0, 12.0)


def test_rates_are_settings_including_no_vat(client, db):
    client.post("/reglages/getaround", data={"getaround_fee_rate": "15", "getaround_vat_rate": "0", "getaround_fee_vat_rate": "20"})
    a = getaround_money.compute(org_(db), payout=85)  # 85 ÷ 0,85 = 100 € ; société non redevable : HT = TTC
    assert (a.gross_ttc, round(a.ht, 2), a.fee_ttc, a.vat_rate) == (100.0, 100.0, 15.0, 0)
    page = client.get("/reglages").text
    assert 'name="getaround_fee_rate"' in page and 'value="15"' in page


def test_exact_amounts_from_the_owner_space_take_priority(client, fleet, db):
    gimport(client, [row(montant=97.50, prix_ttc=110, frais_service=12.50)])
    b = db.query(Booking).one()
    assert (b.price_ttc, b.platform_fee, b.payout, round(b.price_ht, 2)) == (110.0, 12.50, 97.50, 91.67)
    gimport(client, [row(getaround_id="2", prix_ttc=80)])  # prix seul : frais au taux réglé, virement déduit
    b2 = db.query(Booking).filter_by(external_id="2").one()
    assert (b2.platform_fee, b2.payout) == (8.0, 72.0)


def test_inconsistent_amounts_are_refused(client, fleet, db):
    page = gimport(client, [row(montant=100, prix_ttc=90)])  # virement > prix : frais négatifs
    assert "Montants incohérents" in page and "Erreur : 1" in page and db.query(Booking).count() == 0


def test_existing_rentals_are_converted_once_and_reimport_is_unchanged(client, fleet, db):
    vehicle, _ = fleet
    start = (now() - timedelta(days=3)).replace(hour=9, minute=0, second=0, microsecond=0)
    old = Booking(org_id=vehicle.org_id, vehicle_id=vehicle.id, source="getaround", external_id="1", vat_rate=0,
                  price_ht=85.40, starts_at=start, ends_at=start + timedelta(hours=10), status="completed")
    db.add(old)
    db.commit()
    assert getaround_money.migrate_existing(db) == 1
    db.refresh(old)
    assert (old.payout, old.price_ttc, old.platform_fee, old.vat_rate) == (85.40, 94.89, 9.49, 20)
    assert getaround_money.migrate_existing(db) == 0  # une seule fois
    page = gimport(client, [row(montant=85.40, debut=start.strftime("%Y-%m-%dT%H:%M"),
                                fin=(start + timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M"))])
    assert "Inchangée : 1" in page  # la tâche planifiée renvoie le même JSON : rien ne bouge


def test_dashboard_margin_and_vat(client, fleet, db):
    vehicle, customer = fleet
    vehicle.monthly_cost = 0
    db.commit()
    gimport(client, [row(montant=108)])                          # 120 TTC = 100 HT ; frais 12 TTC = 10 HT
    gimport(client, [row(getaround_id="2", montant=-51.20, retenues=103.40)])  # 58 TTC ; frais 5,80 ; retenues 103,40
    start = now() - timedelta(days=2)
    db.add(Booking(org_id=vehicle.org_id, vehicle_id=vehicle.id, customer_id=customer.id, source="direct", historical=True,
                   starts_at=start, ends_at=start + timedelta(hours=5), price_ht=200, vat_rate=20))
    db.commit()
    d = dashboard.compute(db, vehicle.org_id, "annee")
    assert round(d["revenue_by_source"]["getaround"], 2) == round(100 + 58 / 1.2, 2)
    assert round(d["costs_by_category"]["Frais de service Getaround"], 2) == round(10 + 5.80 / 1.2, 2)
    assert d["costs_by_category"]["Retenues Getaround (carburant, frais…)"] == 103.40
    fees_and_deductions = (10 + 5.80 / 1.2) + 103.40  # aucune autre charge sur cette flotte
    assert round(d["costs"], 2) == round(fees_and_deductions, 2)
    assert round(d["margin"], 2) == round(100 + 58 / 1.2 + 200 - fees_and_deductions, 2)
    vat = d["vat"]
    assert vat["collected"] == round(20 + (58 - 48.33) + 40, 2)  # Getaround 20 + 9,67 ; direct 40
    assert vat["deductible_fees"] == round(2 + (5.80 - 4.83), 2)
    assert vat["payouts"] == round(108 - 51.20, 2)
    page = client.get("/?p=annee").text
    assert "TVA collectée" in page and "TVA déductible" in page and "Virements des plateformes" in page


def test_direct_rentals_are_untouched(client, fleet, db):
    vehicle, customer = fleet
    start = now() + timedelta(days=3)
    client.post("/locations", data={"vehicle_id": vehicle.id, "customer_id": customer.id,
                                    "starts_at": start.isoformat(timespec="minutes"),
                                    "ends_at": (start + timedelta(hours=8)).isoformat(timespec="minutes")})
    b = db.query(Booking).one()
    assert (b.price_ht, b.platform_fee, b.payout) == (90.0, None, None)
    assert getaround_money.migrate_existing(db) == 0
