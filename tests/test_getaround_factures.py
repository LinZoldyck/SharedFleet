"""Montants réels lus dans les factures propriétaire Getaround (API) : prix, frais, retenues, revenus complémentaires."""
import json
from datetime import timedelta

import httpx

from app.models import Booking, BookingCharge, Organization
from app.services import getaround, settings
from app.timeutil import now, to_iso

from .test_integrations import FakeGetaround

# Facture réelle (lien PDF retiré) : 101 + 147 + 7,14 − 10,10 − 36,80 = 208,24 € versés au propriétaire
INVOICE = {"id": 87734478, "product_type": "Rental", "product_id": 77, "emitted_at": "2026-12-08T18:09:31.000Z",
           "total_price": -20824, "currency": "EUR", "entity_type": "Company",
           "charges": [{"type": "driver_rental_payment", "amount": 10100}, {"type": "mileage_package", "amount": 14700},
                       {"type": "extra_distance_payment", "amount": 714}, {"type": "drivy_service_fee", "amount": -1010},
                       {"type": "driver_gas_compensation", "amount": -3680}]}
LATE = {"id": 87734999, "product_type": "Rental", "product_id": 77, "total_price": -2500, "currency": "EUR",
        "charges": [{"type": "late_return_fee", "amount": 2500}]}


class WithInvoices(FakeGetaround):
    def __init__(self, *a, invoices=(INVOICE,)):
        super().__init__(*a)
        self.invoices = {i["id"]: i for i in invoices}
        self.reads = []

    def __call__(self, request):
        path = request.url.path.removeprefix("/owner/v1")
        if path == "/invoices.json":
            return httpx.Response(200, json=[{"id": i} for i in self.invoices])
        if path.startswith("/invoices/"):
            iid = int(path.split("/")[-1].removesuffix(".json"))
            self.reads.append(iid)
            return httpx.Response(200, json=self.invoices[iid])
        return super().__call__(request)


def setup(monkeypatch, db, fake):
    org = db.query(Organization).one()
    settings.update(org, {"getaround_token": "TOKEN"})
    db.commit()
    monkeypatch.setattr(getaround, "client_for", lambda o: getaround.GetaroundClient("TOKEN", transport=httpx.MockTransport(fake)))
    return org


def test_invoice_gives_real_amounts_and_extras(client, fleet, db, monkeypatch):
    fake = WithInvoices(now() - timedelta(days=3), now() - timedelta(days=2))
    org = setup(monkeypatch, db, fake)
    stats = getaround.sync_all(db, org)
    assert stats["invoices"] == 1
    b = db.query(Booking).one()
    assert (b.price_ttc, b.platform_fee, b.deductions, b.payout) == (101.0, 10.10, 36.80, 208.24)
    assert sorted((c.kind, c.amount_ttc, c.source) for c in b.charges) == [
        ("forfait_km", 147.0, "getaround"), ("km_supplementaires", 7.14, "getaround")]
    assert b.getaround_invoices == "87734478"
    # 2e synchro : facture déjà appliquée, pas relue, rien ne change (le prix « price » de la location ne l'écrase pas)
    fake.reads.clear()
    assert getaround.sync_all(db, org)["invoices"] == 0 and fake.reads == []
    db.expire_all()
    b = db.query(Booking).one()
    assert (b.price_ttc, b.payout, len(b.charges)) == (101.0, 208.24, 2)


def test_later_invoice_adds_up_and_manual_charges_are_kept(client, fleet, db, monkeypatch):
    fake = WithInvoices(now() - timedelta(days=3), now() - timedelta(days=2))
    org = setup(monkeypatch, db, fake)
    getaround.sync_all(db, org)
    b = db.query(Booking).one()
    client.post(f"/locations/{b.id}/revenus", data={"kind": "nettoyage", "amount": "30", "vat_rate": "20"})
    fake.invoices[LATE["id"]] = LATE  # frais de retard facturés après coup, dans une autre facture
    assert getaround.sync_all(db, org)["invoices"] == 1
    db.expire_all()
    b = db.query(Booking).one()
    assert b.payout == 233.24 and b.price_ttc == 101.0 and b.getaround_invoices == "87734478,87734999"
    assert sorted((c.kind, c.amount_ttc, c.source) for c in b.charges) == [
        ("forfait_km", 147.0, "getaround"), ("km_supplementaires", 7.14, "getaround"),
        ("nettoyage", 30.0, "manual"), ("retard", 25.0, "getaround")]


def test_manual_import_does_not_override_invoice_amounts(client, fleet, db, monkeypatch):
    fake = WithInvoices(now() - timedelta(days=3), now() - timedelta(days=2))
    org = setup(monkeypatch, db, fake)
    getaround.sync_all(db, org)
    b = db.query(Booking).one()
    row = {"getaround_id": "77", "plaque": "AB123CD", "debut": to_iso(b.starts_at)[:16], "fin": to_iso(b.ends_at)[:16],
           "montant": 150, "statut": "confirmee", "km": 320,
           "revenus_complementaires": [{"type": "carburant", "montant": 40}]}
    page = client.post("/locations/import-getaround", data={"payload": json.dumps([row]), "action": "import"}).text
    assert "Montants repris des factures Getaround" in page
    db.expire_all()
    b = db.query(Booking).one()
    assert (b.price_ttc, b.payout) == (101.0, 208.24) and b.imported_km == 320
    assert db.query(BookingCharge).filter_by(source="import").count() == 0


def test_unknown_charge_types_are_kept_visible():
    assert getaround.charge_kind("driver_late_return_fee") == "retard"
    assert getaround.charge_kind("cleaning_fee") == "nettoyage"
    assert getaround.charge_kind("something_new") == "autre"


def test_invoice_without_deductions_survives_next_sync(client, fleet, db, monkeypatch):
    plain = {**INVOICE, "total_price": -24490, "charges": [c for c in INVOICE["charges"] if c["type"] != "driver_gas_compensation"]}
    fake = WithInvoices(now() - timedelta(days=3), now() - timedelta(days=2), invoices=(plain,))
    org = setup(monkeypatch, db, fake)
    getaround.sync_all(db, org)
    getaround.sync_all(db, org)  # le prix « price » (120,50 €) de la fiche location ne doit pas écraser la facture
    db.expire_all()
    b = db.query(Booking).one()
    assert (b.price_ttc, b.platform_fee, b.payout) == (101.0, 10.10, 244.90)


def charges(b):
    return sorted((c.kind, c.amount_ttc, c.vat_rate) for c in b.charges)


def test_insurance_ignored_when_option_off(client, fleet, db, monkeypatch):
    org = setup(monkeypatch, db, WithInvoices(now() - timedelta(days=3), now() - timedelta(days=2), invoices=()))
    getaround.sync_all(db, org)
    b = db.query(Booking).one()
    assert b.price_ttc == 120.50 and b.charges == []


def test_insurance_is_a_separate_extra_before_and_after_invoice(client, fleet, db, monkeypatch):
    fake = WithInvoices(now() - timedelta(days=3), now() - timedelta(days=2), invoices=())
    org = setup(monkeypatch, db, fake)
    settings.update(org, {"getaround_include_insurance": True})
    db.commit()
    getaround.sync_all(db, org)  # sans facture : prix de la location + assurance à part (pas de frais de service dessus)
    b = db.query(Booking).one()
    assert b.price_ttc == 120.50 and b.platform_fee == 12.05 and charges(b) == [("assurance", 8.0, 0.0)]
    assert b.payout == round(120.50 - 12.05 + 8.0, 2)
    getaround.sync_all(db, org)  # resynchro : pas de doublon
    db.expire_all()
    assert len(db.query(Booking).one().charges) == 1
    # la facture arrive : montants réels + assurance lue sur la location, ajoutée au virement
    fake.invoices[INVOICE["id"]] = INVOICE
    getaround.sync_all(db, org)
    db.expire_all()
    b = db.query(Booking).one()
    assert b.price_ttc == 101.0 and b.payout == 216.24
    assert charges(b) == [("assurance", 8.0, 0.0), ("forfait_km", 147.0, 20.0), ("km_supplementaires", 7.14, 20.0)]


def test_insurance_line_in_invoice_is_not_doubled(client, fleet, db, monkeypatch):
    with_ins = {**INVOICE, "total_price": INVOICE["total_price"] - 800,
                "charges": INVOICE["charges"] + [{"type": "insurance_fee_payout", "amount": 800}]}
    fake = WithInvoices(now() - timedelta(days=3), now() - timedelta(days=2), invoices=(with_ins,))
    org = setup(monkeypatch, db, fake)
    settings.update(org, {"getaround_include_insurance": True})
    db.commit()
    getaround.sync_all(db, org)
    b = db.query(Booking).one()
    assert b.payout == 216.24 and [c.kind for c in b.charges].count("assurance") == 1


def test_manual_import_insurance_is_an_extra_not_rental_price(client, fleet, db):
    org = db.query(Organization).one()
    settings.update(org, {"getaround_include_insurance": True})
    db.commit()
    start = (now() - timedelta(days=3)).replace(hour=9, minute=0, second=0, microsecond=0)
    row = {"getaround_id": "5", "plaque": "AB123CD", "debut": f"{start:%Y-%m-%dT%H:%M}",
           "fin": f"{start + timedelta(hours=10):%Y-%m-%dT%H:%M}", "montant": 85.40, "assurance": 8, "statut": "confirmee"}
    post = lambda: client.post("/locations/import-getaround", data={"payload": json.dumps([row]), "action": "import"}).text  # noqa: E731
    post()
    b = db.query(Booking).one()
    assert (b.price_ttc, b.payout) == (94.89, 93.40)  # le prix de la location ne contient pas l'assurance
    assert [(c.kind, c.amount_ttc, c.vat_rate) for c in b.charges] == [("assurance", 8.0, 0.0)]
    assert "Inchangée : 1" in post()


def test_toggling_insurance_reprocesses_old_rentals_once(client, fleet, db, monkeypatch):
    fake = WithInvoices(now() - timedelta(days=20), now() - timedelta(days=19))
    org = setup(monkeypatch, db, fake)
    getaround.sync_all(db, org)
    b = db.query(Booking).one()
    assert b.payout == 208.24 and "assurance" not in [c.kind for c in b.charges]
    getaround.sync_all(db, org)  # terminée depuis plus de 7 jours, facture connue : rien n'est relu
    fake.reads.clear()
    getaround.sync_all(db, org)
    assert fake.reads == []
    client.post("/reglages/getaround", data={"getaround_include_insurance": "on", "getaround_fee_rate": "10",
                                             "getaround_vat_rate": "20", "getaround_fee_vat_rate": "20"})
    db.expire_all()
    org = db.query(Organization).one()
    assert settings.get(org, "getaround_include_insurance") and settings.get(org, "getaround_full_resync")
    getaround.sync_all(db, org)  # option changée : relecture complète, une seule fois
    db.expire_all()
    b = db.query(Booking).one()
    assert b.payout == 216.24 and [c.kind for c in b.charges].count("assurance") == 1
    assert b.getaround_invoices == "87734478"
    fake.reads.clear()
    getaround.sync_all(db, org)
    assert fake.reads == []


# Relevés réels (location 10576285) : 107 640 → 108 974 km, carburant 80 % → 100 %
CHECKIN = {"rental_id": 77, "mileage": 107640, "fuel_level": 80, "fuel_level_auto": True,
           "occurred_at": "2026-12-04T08:31:24.000+01:00"}
CHECKOUT = {"rental_id": 77, "mileage": 108974, "fuel_level": 100, "fuel_level_auto": True, "distance_driven": 1334,
            "occurred_at": "2026-12-06T18:33:39.000+01:00"}


class WithInspections(WithInvoices):
    style = "check_in"  # le chemin qui répond chez Getaround (l'autre variante renvoie 404)

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.inspections = {"checkin": CHECKIN, "checkout": CHECKOUT}

    def __call__(self, request):
        path = request.url.path.removeprefix("/owner/v1")
        for kind, data in self.inspections.items():
            name = kind if self.style == "checkin" else kind[:5] + "_" + kind[5:]
            if path == f"/rentals/77/{name}.json":
                return httpx.Response(200, json=data)
        return super().__call__(request)


def test_getaround_inspections_are_recorded_once(client, fleet, db, monkeypatch):
    fake = WithInspections(now() - timedelta(days=3), now() - timedelta(days=2), invoices=())
    org = setup(monkeypatch, db, fake)
    assert getaround.sync_all(db, org)["inspections"] == 2
    b = db.query(Booking).one()
    cin, cout = b.inspection("checkin"), b.inspection("checkout")
    assert (cin.mileage, cin.fuel_level, cout.mileage, cout.fuel_level) == (107640, 80, 108974, 100)
    assert "1334 km parcourus" in cout.notes and cout.created_at.hour == 18
    assert "108974" in client.get(f"/locations/{b.id}").text
    fake.calls = []
    assert getaround.sync_all(db, org)["inspections"] == 0  # déjà enregistrés : plus demandés
    assert not any("check" in c for c in fake.calls)
    assert getaround._inspection_style == "{part}_{rest}"


def test_rental_without_inspection_yet(client, fleet, db, monkeypatch):
    fake = WithInspections(now() - timedelta(hours=2), now() + timedelta(hours=5), invoices=())
    fake.inspections = {"checkin": CHECKIN}
    org = setup(monkeypatch, db, fake)
    assert getaround.sync_all(db, org)["inspections"] == 1  # en cours : départ seulement
    b = db.query(Booking).one()
    assert b.inspection("checkin") and not b.inspection("checkout")
