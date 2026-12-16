"""Entretien et usure : kilométrage depuis les états des lieux, échéances, carnet, coûts, alertes."""
from datetime import date, timedelta

from app.models import Booking, Expense, Inspection, MaintenanceItem, MaintenanceRecord, OdometerReading
from app.services import dashboard, maintenance
from app.timeutil import now

from .conftest import new_client


def _trip(db, vehicle, days_ago: int, km_start: int, km_end: int, source="getaround"):
    start = now() - timedelta(days=days_ago)
    b = Booking(org_id=vehicle.org_id, vehicle_id=vehicle.id, source=source, external_id=str(days_ago), vat_rate=0,
                starts_at=start, ends_at=start + timedelta(hours=8), price_ht=100, status="completed")
    b.inspections += [Inspection(kind="checkin", mileage=km_start, created_at=start),
                      Inspection(kind="checkout", mileage=km_end, created_at=start + timedelta(hours=8))]
    db.add(b)
    db.commit()
    return b


def _item(db, vehicle, label="Vidange", km=20000, months=12, **kw):
    item = MaintenanceItem(org_id=vehicle.org_id, vehicle_id=vehicle.id, label=label, interval_km=km, interval_months=months, **kw)
    db.add(item)
    db.commit()
    return item


def test_mileage_and_rate_come_from_every_source(fleet, db):
    vehicle, _ = fleet
    _trip(db, vehicle, 90, 50_000, 50_400)
    _trip(db, vehicle, 30, 52_000, 52_600, source="turo")
    db.add(OdometerReading(org_id=vehicle.org_id, vehicle_id=vehicle.id, read_on=now().date() - timedelta(days=1), mileage=53_100))
    db.add(OdometerReading(org_id=vehicle.org_id, vehicle_id=vehicle.id, read_on=now().date(), mileage=5_310))  # faute de frappe
    db.commit()
    row = maintenance.fleet(db, vehicle.org_id)[0]
    assert row["reading"].km == 53_100 and row["reading"].source == "relevé manuel"  # un compteur ne recule pas
    assert round(row["rate"]) == round((53_100 - 50_000) / 89)
    assert {r.source for r in row["readings"]} == {"état des lieux Getaround", "relevé Turo", "relevé manuel"}


def test_due_status_by_km_and_by_date(fleet, db):
    vehicle, _ = fleet
    _trip(db, vehicle, 60, 100_000, 103_000)
    today = now().date()
    ok = _item(db, vehicle, "Filtre", km=40_000, months=None, base_km=100_000)
    soon = _item(db, vehicle, "Pneus", km=3_400, months=None, base_km=100_000)  # 88 % de l'intervalle
    late_km = _item(db, vehicle, "Vidange", km=2_000, months=24, base_km=100_000, base_on=today)
    late_date = _item(db, vehicle, "Contrôle technique", km=None, months=12, base_on=today - timedelta(days=400))
    unknown = _item(db, vehicle, "Batterie", km=60_000, months=None)
    dues = {d.item.label: d for d in maintenance.fleet(db, vehicle.org_id)[0]["dues"]}
    assert dues["Filtre"].status == "ok" and dues["Filtre"].km_left == 37_000
    assert dues["Pneus"].status == "soon"
    assert dues["Vidange"].status == "late" and dues["Vidange"].km_left == -1_000
    assert dues["Contrôle technique"].status == "late" and dues["Contrôle technique"].days_left < 0
    assert dues["Batterie"].status == "unknown"
    order = [d.item.label for d in maintenance.fleet(db, vehicle.org_id)[0]["dues"]]
    assert order.index("Vidange") < order.index("Pneus") < order.index("Batterie") < order.index("Filtre")
    assert {ok.id, soon.id, late_km.id, late_date.id, unknown.id}


def test_record_resets_wear_and_uses_known_mileage_when_missing(fleet, db):
    vehicle, _ = fleet
    _trip(db, vehicle, 50, 80_000, 81_000)
    _trip(db, vehicle, 5, 90_000, 90_500)
    item = _item(db, vehicle, "Vidange", km=20_000, months=12, base_km=60_000, base_on=date(2020, 1, 1))
    assert maintenance.fleet(db, vehicle.org_id)[0]["dues"][0].status == "late"
    day = (now() - timedelta(days=40)).date()
    db.add(MaintenanceRecord(org_id=vehicle.org_id, vehicle_id=vehicle.id, done_on=day, items=[item]))  # km non saisi
    db.commit()
    d = maintenance.fleet(db, vehicle.org_id)[0]["dues"][0]
    assert d.last_on == day and d.last_km == 81_000  # kilométrage connu à cette date (état des lieux)
    assert d.status == "ok" and d.next_km == 101_000


def test_template_is_added_once(client, fleet, db):
    vehicle, _ = fleet
    client.post(f"/entretien/{vehicle.id}/plan-type")
    client.post(f"/entretien/{vehicle.id}/plan-type")
    assert db.query(MaintenanceItem).filter_by(vehicle_id=vehicle.id).count() == len(maintenance.TEMPLATE)


def test_pages_render_for_empty_and_filled_fleet(client, fleet, db):
    vehicle, _ = fleet
    page = client.get("/entretien").text
    assert "Pas encore de plan d'entretien" in page and "Appliquer le plan type" in page
    client.post(f"/entretien/{vehicle.id}/plan-type")
    _trip(db, vehicle, 10, 10_000, 10_300)
    assert "Vidange + filtre à huile" in client.get("/entretien").text
    detail = client.get(f"/entretien/{vehicle.id}").text
    assert "Plan d'entretien et usure" in detail and "Carnet d'entretien" in detail and "10 300 km" in detail


def test_intervention_adds_record_and_expense_then_delete_removes_both(client, fleet, db):
    vehicle, _ = fleet
    item = _item(db, vehicle, "Vidange")
    r = client.post(f"/entretien/{vehicle.id}/interventions", data={
        "done_on": now().date().isoformat(), "mileage": "42 000", "items": [str(item.id)], "garage": "Garage du Parc",
        "cost_ht": "189,90", "category": "Entretien", "to_costs": "on", "notes": "Huile 5W30"})
    assert r.status_code == 303
    record = db.query(MaintenanceRecord).one()
    expense = db.get(Expense, record.expense_id)
    assert record.mileage == 42_000 and record.items == [item] and record.cost_ht == 189.9
    assert expense.amount == 189.9 and expense.category == "Entretien" and "Vidange" in expense.label
    assert maintenance.fleet(db, vehicle.org_id)[0]["cost_year"] == 189.9  # compté une seule fois
    client.post(f"/entretien/interventions/{record.id}/supprimer")
    db.expire_all()
    assert db.query(MaintenanceRecord).count() == 0 and db.query(Expense).count() == 0
    assert db.get(MaintenanceItem, item.id)  # le plan reste


def test_intervention_without_costs_and_validation(client, fleet, db):
    vehicle, _ = fleet
    tomorrow = (now() + timedelta(days=1)).date().isoformat()
    client.post(f"/entretien/{vehicle.id}/interventions", data={"done_on": tomorrow, "title": "Pare-brise"})
    client.post(f"/entretien/{vehicle.id}/interventions", data={"done_on": now().date().isoformat()})  # rien de coché
    assert db.query(MaintenanceRecord).count() == 0
    client.post(f"/entretien/{vehicle.id}/interventions", data={"done_on": now().date().isoformat(), "title": "Pare-brise",
                                                                 "cost_ht": "300"})  # case « coûts » décochée
    record = db.query(MaintenanceRecord).one()
    assert record.expense_id is None and db.query(Expense).count() == 0
    assert maintenance.fleet(db, vehicle.org_id)[0]["cost_year"] == 300


def test_deleting_the_expense_keeps_the_record(client, fleet, db):
    vehicle, _ = fleet
    client.post(f"/entretien/{vehicle.id}/interventions", data={"done_on": now().date().isoformat(), "title": "Pneus",
                                                                 "cost_ht": "400", "to_costs": "on", "category": "Pneus"})
    expense = db.query(Expense).one()
    client.post(f"/couts/{expense.id}/supprimer")
    db.expire_all()
    assert db.query(MaintenanceRecord).one().expense_id is None


def test_item_edit_delete_and_reading(client, fleet, db):
    vehicle, _ = fleet
    client.post(f"/entretien/{vehicle.id}/points", data={"label": "Batterie", "interval_months": "48"})
    client.post(f"/entretien/{vehicle.id}/points", data={"label": "Sans intervalle"})  # refusé
    item = db.query(MaintenanceItem).one()
    assert item.interval_km is None and item.interval_months == 48
    client.post(f"/entretien/points/{item.id}", data={"label": "Batterie", "interval_km": "100 000", "base_km": "12000"})
    db.expire_all()
    assert item.interval_km == 100_000 and item.interval_months is None and item.base_km == 12_000
    record = MaintenanceRecord(org_id=vehicle.org_id, vehicle_id=vehicle.id, done_on=now().date(), items=[item])
    db.add(record)
    db.commit()
    client.post(f"/entretien/points/{item.id}/supprimer")
    db.expire_all()
    assert db.query(MaintenanceItem).count() == 0 and db.query(MaintenanceRecord).one().items == []
    client.post(f"/entretien/{vehicle.id}/releve", data={"mileage": "15 500", "read_on": now().date().isoformat()})
    client.post(f"/entretien/{vehicle.id}/releve", data={"mileage": "abc"})
    assert [r.mileage for r in db.query(OdometerReading)] == [15_500]


def test_alerts_feed_menu_and_dashboard(client, fleet, db):
    vehicle, _ = fleet
    assert dashboard.todo_counts(db, vehicle.org_id)["maintenance"] == 0
    _item(db, vehicle, "Contrôle technique", km=None, months=12, base_on=now().date() - timedelta(days=400))
    assert dashboard.todo_counts(db, vehicle.org_id)["maintenance"] == 1
    assert "1 entretien(s) à prévoir" in client.get("/").text
    assert '<em class="count">1</em>' in client.get("/entretien").text


def test_viewer_sees_but_cannot_change(client, fleet, db):
    vehicle, _ = fleet
    client.post("/utilisateurs", data={"name": "Vic", "email": "vic@test.fr", "role": "viewer", "password": "motdepasse-solide"})
    viewer = new_client()
    viewer.post("/connexion", data={"email": "vic@test.fr", "password": "motdepasse-solide"})
    assert viewer.get(f"/entretien/{vehicle.id}").status_code == 200
    assert "Saisir une intervention" not in viewer.get(f"/entretien/{vehicle.id}").text
    assert viewer.post(f"/entretien/{vehicle.id}/plan-type").status_code == 403
    assert db.query(MaintenanceItem).count() == 0


def test_other_company_cannot_reach_vehicle(client, fleet):
    vehicle, _ = fleet
    other = new_client()
    other.post("/inscription", data={"company": "Autre", "name": "Bob", "email": "bob@autre.fr", "password": "motdepasse-solide"})
    assert other.get(f"/entretien/{vehicle.id}").status_code == 404
    assert other.post(f"/entretien/{vehicle.id}/releve", data={"mileage": "1"}).status_code == 404


def test_add_months_clamps_end_of_month():
    assert maintenance.add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert maintenance.add_months(date(2026, 11, 15), 14) == date(2028, 1, 15)


def test_more_recent_starting_point_beats_older_record(fleet, db):
    """Point de départ saisi après la dernière intervention du carnet (ex. vidange faite ailleurs) : il prime."""
    vehicle, _ = fleet
    _trip(db, vehicle, 5, 90_000, 90_500)
    item = _item(db, vehicle, "Vidange", km=20_000, months=None, base_km=88_000, base_on=(now() - timedelta(days=20)).date())
    db.add(MaintenanceRecord(org_id=vehicle.org_id, vehicle_id=vehicle.id, done_on=(now() - timedelta(days=300)).date(),
                             mileage=60_000, items=[item]))
    db.commit()
    d = maintenance.fleet(db, vehicle.org_id)[0]["dues"][0]
    assert d.last_km == 88_000 and d.status == "ok"
