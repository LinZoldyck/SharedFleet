"""Import des voyages Turo depuis l'export CSV « revenus des voyages »."""
import csv
import io
from datetime import timedelta

from app.models import Booking, BookingCharge, Inspection, Organization
from app.services import dashboard, settings, turo_import
from app.timeutil import now

URL = "/locations/import-turo"
# En-tête exact de l'export Turo (décembre 2026)
HEADER = ["Numéro de réservation", "Invité", "Véhicule", "Nom du véhicule", "Identifiant du véhicule", "Code VIN",
          "Début du voyage", "Fin du voyage", "Lieu de prise en charge", "Lieu de retour", "Statut du voyage",
          "Relevé du compteur à la prise en charge", "Relevé du compteur au retour", "Distance parcourue",
          "Jours de voyage", "Prix du voyage", "Majoration tarifaire", "Réduction pour 3 jours ou plus",
          "Réduction pour 7 jours ou plus", "Réduction pour 2 semaines", "Réduction pour 3 semaines",
          "Réduction pour 30 jours ou plus", "Réduction pour deux mois", "Réduction pour 3 mois",
          "Réservation non remboursable", "Réduction pour réservation anticipée", "Crédit promotionnel pour hôtes",
          "Livraison", "Distance supplémentaire", "Suppléments", "Frais d’annulation", "Utilisation supplémentaire",
          "Pénalités de retard", "Frais pour retour problématique", "Frais d’exploitation aéroportuaire",
          "Crédit de stationnement à l’aéroport", "Péages et contraventions", "Recharge du véhicule pendant le voyage",
          "Recharge du véhicule à la fin du voyage", "Tabagisme", "Nettoyage", "Pénalités (payées à l’hôte)",
          "Remboursement des frais de carburant", "Frais de carburant", "Autres frais", "TVA", "Total des revenus"]


def eur(x):
    return f"{x:.2f} €".replace(".", ",")


def trip(num, start, hours=4, status="Terminé", price=36.55, total=None, odo=None, **fees):
    line = {h: eur(0) for h in HEADER[15:]}
    line.update({"Numéro de réservation": num, "Invité": "Martin L.", "Véhicule": "Renault (FR #AB-123-CD)",
                 "Nom du véhicule": "Renault MASTER III 2020", "Identifiant du véhicule": "4005965", "Code VIN": "",
                 "Début du voyage": start.strftime("%Y-%m-%d %I:%M %p"),
                 "Fin du voyage": (start + timedelta(hours=hours)).strftime("%Y-%m-%d %I:%M %p"),
                 "Lieu de prise en charge": "Pantin", "Lieu de retour": "Pantin", "Statut du voyage": status,
                 "Relevé du compteur à la prise en charge": str(odo[0]) if odo else "",
                 "Relevé du compteur au retour": str(odo[1]) if odo else "",
                 "Distance parcourue": str(odo[1] - odo[0]) if odo else "", "Jours de voyage": "1",
                 "Prix du voyage": eur(price)})
    for col, amount in fees.items():
        line[col] = eur(amount)
    line["Total des revenus"] = eur(total if total is not None else price + sum(fees.values()))
    return line


def export(*trips):
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=HEADER, quoting=csv.QUOTE_ALL)
    w.writeheader()
    w.writerows(trips)
    return "﻿" + out.getvalue()


def post(client, text, action="import", as_file=False):
    if as_file:
        return client.post(URL, data={"action": action}, files={"fichier": ("trip_earnings_export.csv", text.encode(), "text/csv")}).text
    return client.post(URL, data={"payload": text, "action": action}).text


PAST = (now() - timedelta(days=5)).replace(hour=8, minute=30, second=0, microsecond=0)
FUTURE = (now() + timedelta(days=3)).replace(hour=9, minute=30, second=0, microsecond=0)


def test_turo_export_is_imported_with_extras_and_odometer(client, fleet, db):
    text = export(trip("64156480", PAST, odo=(52000, 52180), **{"Distance supplémentaire": 12.0, "Nettoyage": 20.0}),
                  trip("64163589", FUTURE, status="Réservés", price=41.65))
    preview = post(client, text, action="preview", as_file=True)
    assert "Créer : 2" in preview and db.query(Booking).count() == 0
    page = post(client, text, as_file=True)
    assert "Créer : 2" in page
    past = db.query(Booking).filter_by(source="turo", external_id="64156480").one()
    assert past.reference == "TU-64156480" and past.payout == 68.55 and past.price_ttc == 36.55  # part Turo 0 %
    assert sorted((c.kind, c.amount_ttc, c.source) for c in past.charges) == [("km_supplementaires", 12.0, "import"), ("nettoyage", 20.0, "import")]
    assert (past.inspection("checkin").mileage, past.inspection("checkout").mileage, past.imported_km) == (52000, 52180, 180)
    assert past.renter_label == "Martin L." and past.status == "completed"
    future = db.query(Booking).filter_by(external_id="64163589").one()
    assert future.status == "confirmed" and future.price_ttc == 41.65 and not future.inspections
    assert "Inchangée : 2" in post(client, text)  # idempotent
    assert db.query(Booking).count() == 2 and db.query(Inspection).count() == 2 and db.query(BookingCharge).count() == 2
    assert "Turo" in client.get("/locations?f=turo").text and "TU-64156480" in client.get("/locations?f=turo").text


def test_turo_fee_rate_rebuilds_revenue_and_costs(client, fleet, db):
    client.post("/reglages/turo", data={"turo_fee_rate": "25", "turo_fee_vat_rate": "20"})
    post(client, export(trip("1", PAST, price=75.0)))
    b = db.query(Booking).one()
    assert (b.price_ttc, b.platform_fee, b.payout) == (100.0, 25.0, 75.0)  # 75 € versés = 75 % de 100 €
    d = dashboard.compute(db, b.org_id, "annee")
    assert d["revenue_by_source"]["turo"] == round(b.revenue_ht, 2) or abs(d["revenue_by_source"]["turo"] - b.revenue_ht) < 0.01
    assert "Turo" in client.get("/").text


def test_cancelled_and_unknown_vehicle(client, fleet, db):
    unknown = trip("2", PAST)
    unknown["Véhicule"] = "Peugeot (FR #ZZ-999-ZZ)"
    page = post(client, export(trip("3", PAST, status="Annulé", price=0, total=0), unknown))
    assert "ZZ-999-ZZ" in page and db.query(Booking).count() == 0
    post(client, export(trip("3", PAST)))
    assert "Annuler : 1" in post(client, export(trip("3", PAST, status="Annulé")))
    assert db.query(Booking).one().status == "cancelled"


def test_not_a_turo_export(client, fleet, db):
    assert "ne ressemble pas" in post(client, "a,b\n1,2\n")
    assert turo_import.plate_of("Hermann's Renault (FR #FS557HR)") == "FS557HR"
    assert turo_import._money("1 234,50 €") == 1234.5 and turo_import._money("-5,00 €") == -5.0


def test_no_message_is_sent(client, fleet, db, monkeypatch):
    from app.services import bookings
    monkeypatch.setattr(bookings, "send_sms", lambda *a: (_ for _ in ()).throw(AssertionError("SMS envoyé")))
    post(client, export(trip("9", now() + timedelta(minutes=10), status="Réservés")))
    from app.services import scheduler
    assert scheduler.send_due_codes() == 0


def test_stylesheet_url_changes_with_its_content(client, fleet, db):
    """Après une mise à jour, le navigateur doit recharger la feuille de style (couleur Turo, barres du planning)."""
    from app import web
    page = client.get("/locations").text
    assert f'href="{web.asset("app.css")}"' in page and "?v=" in web.asset("app.css")
    assert ".plan a.bar.turo" in client.get(web.asset("app.css")).text
    post(client, export(trip("7", FUTURE, status="Réservés")))
    page = client.get("/locations").text
    assert 'class="bar turo"' in page and "Turo</span>" in page
