"""Garde-fou : le nombre de requêtes SQL d'une page ne doit pas grandir avec le nombre de locations (N+1)."""
from datetime import timedelta

from sqlalchemy import event

from app.db import engine
from app.models import Booking, BookingCharge
from app.timeutil import now


def _queries(client, path: str) -> int:
    count = [0]

    def tick(*_args, **_kwargs):
        count[0] += 1

    event.listen(engine, "before_cursor_execute", tick)
    try:
        assert client.get(path).status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", tick)
    return count[0]


def _add_bookings(db, vehicle, customer, n: int, offset: int):
    start = now() - timedelta(days=60)
    for i in range(n):
        b = Booking(org_id=vehicle.org_id, vehicle_id=vehicle.id, customer_id=customer.id, source="direct", historical=True,
                    starts_at=start + timedelta(days=offset + i), ends_at=start + timedelta(days=offset + i, hours=5),
                    price_ht=100, vat_rate=20)
        b.charges.append(BookingCharge(org_id=vehicle.org_id, kind="carburant", amount_ttc=12))
        db.add(b)
    db.commit()


def test_query_count_does_not_grow_with_bookings(client, fleet, db):
    vehicle, customer = fleet
    _add_bookings(db, vehicle, customer, 3, 0)
    few = {p: _queries(client, p) for p in ("/", "/locations?f=toutes")}
    _add_bookings(db, vehicle, customer, 20, 10)
    many = {p: _queries(client, p) for p in ("/", "/locations?f=toutes")}
    assert many == few
