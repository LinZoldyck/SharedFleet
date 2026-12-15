"""Créneaux fermés sur Getaround : locations directes et voyages Turo, mémorisés et rattrapés à chaque synchro."""
from datetime import timedelta

from app.models import Booking, Customer, Vehicle
from app.services import getaround, settings
from app.timeutil import now

from .test_integrations import connected  # noqa: F401  (fixture)
from .test_turo_import import export, post, trip


def create_direct(client, db, days=5):
    vehicle, customer = db.query(Vehicle).one(), db.query(Customer).first()
    start = (now() + timedelta(days=days)).replace(hour=8, minute=0, second=0, microsecond=0)
    client.post("/locations", data={"vehicle_id": vehicle.id, "customer_id": customer.id, "starts_at": start.isoformat(),
                                    "ends_at": (start + timedelta(hours=4)).isoformat()})
    return db.query(Booking).filter_by(source="direct").order_by(Booking.id.desc()).first()


def posts(fake):
    return [m for m, _ in fake.unavailabilities if m == "POST"]


def test_booking_created_before_api_worked_is_caught_up_once(client, connected, db):  # noqa: F811
    org, fake = connected
    getaround.sync_cars(db, org, getaround.client_for(org))
    token = settings.get(org, "getaround_token")
    settings.update(org, {"getaround_token": ""})
    org.settings = {k: v for k, v in org.settings.items() if k != "getaround_token"}  # jeton absent à la création
    db.commit()
    b = create_direct(client, db)
    assert fake.unavailabilities == [] and b.calendar_blocked_from is None
    assert "Non bloqué" in client.get(f"/locations/{b.id}").text
    settings.update(org, {"getaround_token": token})
    db.commit()
    assert getaround.sync_all(db, org)["calendar"] == 1  # rattrapé à la synchro
    db.expire_all()
    b = db.get(Booking, b.id)
    assert posts(fake) == ["POST"] and b.calendar_blocked_from == b.starts_at
    assert "Créneau bloqué" in client.get(f"/locations/{b.id}").text
    getaround.sync_all(db, org)
    assert posts(fake) == ["POST"]  # déjà bloqué : pas reposé


def test_failed_block_is_retried(client, connected, db, monkeypatch):  # noqa: F811
    org, fake = connected
    getaround.sync_cars(db, org, getaround.client_for(org))
    real = getaround.GetaroundClient.create_unavailability
    monkeypatch.setattr(getaround.GetaroundClient, "create_unavailability",
                        lambda *a, **kw: (_ for _ in ()).throw(getaround.GetaroundError("Getaround a répondu 500.")))
    page = client.get(f"/locations/{create_direct(client, db).id}").text
    assert "nouvel essai toutes les 5 minutes" in page
    b = db.query(Booking).filter_by(source="direct").one()
    assert b.calendar_error and b.calendar_blocked_from is None
    monkeypatch.setattr(getaround.GetaroundClient, "create_unavailability", real)
    getaround.sync_calendar(db, org)
    db.refresh(b)
    assert b.calendar_blocked_from and b.calendar_error == "" and posts(fake) == ["POST"]


def test_cancel_releases_the_blocked_slot(client, connected, db):  # noqa: F811
    org, fake = connected
    getaround.sync_cars(db, org, getaround.client_for(org))
    b = create_direct(client, db)
    client.post(f"/locations/{b.id}/annuler")
    db.refresh(b)
    assert [m for m, _ in fake.unavailabilities] == ["POST", "DELETE"] and b.calendar_blocked_from is None
    getaround.sync_calendar(db, org)
    assert len(fake.unavailabilities) == 2  # rien à refaire


def test_turo_trips_block_move_and_release(client, connected, db):  # noqa: F811
    org, fake = connected
    getaround.sync_cars(db, org, getaround.client_for(org))
    start = (now() + timedelta(days=3)).replace(hour=9, minute=30, second=0, microsecond=0)
    past = (now() - timedelta(days=3)).replace(hour=9, minute=30, second=0, microsecond=0)
    post(client, export(trip("1", start, status="Réservés"), trip("2", past)))
    assert posts(fake) == ["POST"]  # voyage à venir seulement
    b = db.query(Booking).filter_by(external_id="1").one()
    assert b.calendar_blocked_from == b.starts_at
    post(client, export(trip("1", start + timedelta(days=1), status="Réservés")))  # dates changées chez Turo
    assert [m for m, _ in fake.unavailabilities] == ["POST", "DELETE", "POST"]
    post(client, export(trip("1", start + timedelta(days=1), status="Annulé")))
    assert [m for m, _ in fake.unavailabilities][-1] == "DELETE"
    db.refresh(b)
    assert b.calendar_blocked_from is None


def test_option_off_blocks_nothing(client, connected, db):  # noqa: F811
    org, fake = connected
    getaround.sync_cars(db, org, getaround.client_for(org))
    settings.update(org, {"getaround_block_calendar": False})
    db.commit()
    create_direct(client, db)
    getaround.sync_calendar(db, org)
    assert fake.unavailabilities == []
