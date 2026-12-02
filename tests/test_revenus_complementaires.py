"""Revenus complémentaires d'une location (frais de retard, km supplémentaires, carburant, gestion d'amende…)."""
import json
from datetime import timedelta

import pytest

from app.models import Booking, BookingCharge, Invoice, Organization
from app.services import dashboard, extra_revenue, settings
from app.timeutil import now

from .conftest import new_client


def gimport(client, rows, action="import"):
    return client.post("/locations/import-getaround", data={"payload": json.dumps(rows), "action": action}).text


def row(**kw):
    start = (now() - timedelta(days=3)).replace(hour=9, minute=0, second=0)
    return {"getaround_id": "1", "plaque": "AB123CD", "debut": start.strftime("%Y-%m-%dT%H:%M"),
            "fin": (start + timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M"), "statut": "confirmee", **kw}


LATE = [{"type": "retard", "montant": 25, "libelle": "2 h de retard"}]


def test_import_extras_are_taken_out_of_the_payout(client, fleet, db):
    page = gimport(client, [row(montant=110.40, revenus_complementaires=LATE)])
    assert "Créer : 1" in page
    b = db.query(Booking).one()
    assert b.price_ttc == 94.89 and b.payout == 110.40  # (110,40 − 25) ÷ 0,9 = 94,89 € de location
    (c,) = b.charges
    assert (c.kind, c.label, c.amount_ttc, c.vat_rate, c.source, round(c.amount_ht, 2)) == ("retard", "2 h de retard", 25, 20, "import", 20.83)
    assert round(b.revenue_ht, 2) == round(94.89 / 1.2 + 25 / 1.2, 2)
    assert b.vat_collected == round((94.89 - 94.89 / 1.2) + (25 - 25 / 1.2), 2)


def test_extras_reimport_is_idempotent_and_updatable(client, fleet, db):
    rows = [row(montant=110.40, revenus_complementaires=LATE)]
    gimport(client, rows)
    assert "Inchangée : 1" in gimport(client, rows)
    assert "Inchangée : 1" in gimport(client, [row(montant=110.40)])  # absents : ceux déjà importés sont gardés
    db.expire_all()
    assert len(db.query(Booking).one().charges) == 1
    more = [row(montant=130.40, revenus_complementaires=LATE + [{"type": "km_supplementaires", "montant": 20}])]
    assert "revenus complémentaires : 25.00 € → 45.00 € TTC" in gimport(client, more)
    db.expire_all()
    b = db.query(Booking).one()
    assert sorted(c.kind for c in b.charges) == ["km_supplementaires", "retard"] and b.price_ttc == 94.89
    gimport(client, [row(montant=85.40, revenus_complementaires=[])])  # liste vide : on les retire
    db.expire_all()
    assert db.query(BookingCharge).count() == 0


def test_vat_rate_per_type_override_and_settings(client, fleet, db):
    client.post("/reglages/revenus", data={**{f"extra_vat_{k}": "%g" % v[1] for k, v in extra_revenue.KINDS.items()},
                                           "extra_vat_gestion_amende": "10", "getaround_extras_in_payout": "on"})
    gimport(client, [row(montant=150, revenus_complementaires=[
        {"type": "gestion_amende", "montant": 22},                    # taux réglé : 10 %
        {"type": "refacturation_amende", "montant": 35},              # débours : 0 % par défaut
        {"type": "Nettoyage", "montant": 30, "tva": 5.5}])])           # taux forcé sur la ligne ; type sans majuscule
    rates = {c.kind: c.vat_rate for c in db.query(BookingCharge)}
    assert rates == {"gestion_amende": 10, "refacturation_amende": 0, "nettoyage": 5.5}
    assert 'name="extra_vat_gestion_amende" value="10"' in client.get("/reglages").text


def test_extras_paid_outside_the_payout(client, fleet, db):
    settings.update(db.query(Organization).one(), {"getaround_extras_in_payout": False})
    db.commit()
    gimport(client, [row(montant=110.40, revenus_complementaires=LATE)])
    assert db.query(Booking).one().price_ttc == round(110.40 / 0.9, 2)  # le virement ne contient que la location


@pytest.mark.parametrize("extras,message", [
    ([{"type": "pourboire", "montant": 5}], "type « pourboire » inconnu"),
    ([{"type": "retard"}], "« montant » (TTC) est obligatoire"),
    ([{"type": "retard", "montant": -5}], "ne peut pas être négatif"),
    ({"type": "retard", "montant": 5}, "doit être une liste"),
])
def test_invalid_extras_are_rejected(client, fleet, db, extras, message):
    page = gimport(client, [row(montant=100, revenus_complementaires=extras)])
    assert message in page and "Erreur : 1" in page and db.query(Booking).count() == 0


def test_manual_extra_on_getaround_rental(client, fleet, db):
    gimport(client, [row(montant=108, revenus_complementaires=[])])
    b = db.query(Booking).one()
    client.post(f"/locations/{b.id}/revenus", data={"kind": "gestion_amende", "amount": "18", "label": "FPS du 03/11"})
    db.refresh(b)
    assert b.price_ttc == 120 and b.payout == 108  # perçu hors virement : le prix de la location ne bouge pas
    assert round(b.revenue_ht, 2) == 115.0  # 100 + 18 ÷ 1,2
    assert "Inchangée : 1" in gimport(client, [row(montant=108)])  # l'import ne touche pas aux lignes manuelles
    db.expire_all()
    assert db.query(BookingCharge).filter_by(source="manual").count() == 1
    page = client.get(f"/locations/{b.id}").text
    assert "Frais de gestion d&#39;une contravention" in page and "FPS du 03/11" in page


def test_direct_rental_extra_goes_on_the_invoice(client, fleet, db):
    vehicle, customer = fleet
    start = now() - timedelta(days=2)
    client.post("/locations", data={"vehicle_id": vehicle.id, "customer_id": customer.id, "historical": "on",
                                    "starts_at": start.isoformat(timespec="minutes"),
                                    "ends_at": (start + timedelta(hours=8)).isoformat(timespec="minutes")})
    b = db.query(Booking).one()
    client.post(f"/locations/{b.id}/revenus", data={"kind": "retard", "amount": "60"})
    client.post(f"/locations/{b.id}/revenus", data={"kind": "dommages", "amount": "150", "vat": "0"})
    client.post(f"/locations/{b.id}/facturer")
    inv = db.query(Invoice).one()
    assert [(l["unit_price"], l["vat_rate"]) for l in inv.lines[1:]] == [(50.0, 20), (150.0, 0)]
    assert inv.amount_ttc == round(90 * 1.2 + 60 + 150, 2)


def test_dashboard_counts_extras_and_their_vat(client, fleet, db):
    vehicle, _ = fleet
    gimport(client, [row(montant=110.40, revenus_complementaires=LATE + [{"type": "refacturation_amende", "montant": 35}])])
    d = dashboard.compute(db, vehicle.org_id, "annee")
    assert round(d["extras_ht"], 2) == round(25 / 1.2 + 35, 2)
    assert set(d["extras_by_kind"]) == {"Frais de retard", "Refacturation d'amende / FPS (débours)"}
    b = db.query(Booking).one()
    assert round(d["revenue_by_source"]["getaround"], 2) == round(b.price_ht + 25 / 1.2 + 35, 2)
    assert d["vat"]["collected"] == b.vat_collected
    assert "Revenus complémentaires" in client.get("/?p=annee").text


def test_permissions_and_cascade(client, fleet, db):
    gimport(client, [row(montant=108)])
    b = db.query(Booking).one()
    client.post("/utilisateurs", data={"name": "V", "email": "v@test.fr", "role": "viewer", "password": "motdepasse-solide"})
    viewer = new_client()
    viewer.post("/connexion", data={"email": "v@test.fr", "password": "motdepasse-solide"})
    assert viewer.post(f"/locations/{b.id}/revenus", data={"kind": "retard", "amount": "10"}).status_code == 403
    client.post(f"/locations/{b.id}/revenus", data={"kind": "retard", "amount": "10"})
    c = db.query(BookingCharge).one()
    other = new_client()
    other.post("/inscription", data={"company": "Autre", "name": "Bob", "email": "bob@autre.fr", "password": "motdepasse-solide"})
    assert other.post(f"/locations/{b.id}/revenus/{c.id}/supprimer").status_code == 404
    assert client.post(f"/locations/{b.id}/revenus", data={"kind": "retard", "amount": "0"}).status_code == 303
    assert db.query(BookingCharge).count() == 1  # montant nul refusé


def test_fees_only_on_a_past_rental_keeps_price_and_dates(client, fleet, db):
    """Location passée déjà importée : on n'envoie que les frais facturés après coup."""
    gimport(client, [row(montant=85.40)])
    db.expire_all()
    before = db.query(Booking).one()
    dates, price, fee = (before.starts_at, before.ends_at), before.price_ttc, before.platform_fee
    assert price == 94.89 and fee == 9.49
    fees_only = [{"getaround_id": "1", "statut": "confirmee",
                  "revenus_complementaires": [{"type": "carburant", "montant": 22.5}]}]
    preview = gimport(client, fees_only, action="preview")
    assert "Mettre à jour : 1" in preview and "obligatoire" not in preview
    assert "dates :" not in preview and "CA :" not in preview
    gimport(client, fees_only)
    db.expire_all()
    b = db.query(Booking).one()
    assert (b.starts_at, b.ends_at) == dates and b.price_ttc == price and b.platform_fee == fee
    assert [(c.kind, c.amount_ttc, c.source) for c in b.charges] == [("carburant", 22.5, "import")]
    assert b.payout == 85.40 + 22.5  # frais compris dans le virement (option par défaut)
    assert "Inchangée : 1" in gimport(client, fees_only)  # idempotent
    # Le format complet reste valable et cohérent avec la mise à jour partielle
    assert "Inchangée : 1" in gimport(client, [row(montant=107.90, revenus_complementaires=[{"type": "carburant", "montant": 22.5}])])


def test_fees_only_outside_payout_leaves_payout(client, fleet, db):
    client.post("/reglages/revenus", data={f"extra_vat_{k}": "%g" % v[1] for k, v in extra_revenue.KINDS.items()})
    gimport(client, [row(montant=85.40)])
    gimport(client, [{"getaround_id": "1", "statut": "confirmee", "revenus_complementaires": LATE}])
    db.expire_all()
    b = db.query(Booking).one()
    assert b.payout == 85.40 and b.price_ttc == 94.89 and len(b.charges) == 1


def test_partial_row_still_requires_fields_for_unknown_rental(client, fleet, db):
    page = gimport(client, [{"getaround_id": "999", "statut": "confirmee", "revenus_complementaires": LATE}], action="preview")
    assert "« plaque » est obligatoire." in page and "« debut » est obligatoire" in page and "« montant » est obligatoire" in page
    assert db.query(Booking).count() == 0
