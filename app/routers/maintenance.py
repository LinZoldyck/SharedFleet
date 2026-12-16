"""Entretien et usure des véhicules : vue flotte, plan d'entretien, carnet et relevés de compteur."""
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import Expense, MaintenanceItem, MaintenanceRecord, OdometerReading, User, Vehicle
from ..security import current_user, manager
from ..services import maintenance as svc
from ..timeutil import now
from ..web import flash, owned, redirect, render, to_date, to_float, to_int
from .fleet import EXPENSE_CATEGORIES

router = APIRouter()
MAX_KM = 2_000_000


def _km(value) -> int | None:
    km = to_int(value)
    return km if km is not None and 0 <= km <= MAX_KM else None


def _interval(value) -> int | None:
    n = to_int(value)
    return n if n and n > 0 else None


@router.get("/entretien")
def overview(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = svc.fleet(db, user.org_id)
    upcoming = sorted(((x["vehicle"], d) for x in rows for d in x["dues"] if d.status in ("late", "soon")),
                      key=lambda pair: svc._urgency(pair[1]))
    return render(request, "maintenance.html", rows=rows, upcoming=upcoming, today=now().date())


@router.get("/entretien/{vid}")
def vehicle_detail(vid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    v = owned(db, Vehicle, vid, user)
    row = svc.fleet(db, user.org_id, vehicle_id=v.id)[0]
    records = (db.query(MaintenanceRecord).filter_by(org_id=user.org_id, vehicle_id=v.id)
               .order_by(MaintenanceRecord.done_on.desc(), MaintenanceRecord.id.desc()).all())
    return render(request, "maintenance_vehicle.html", v=v, row=row, records=records, today=now().date(),
                  categories=EXPENSE_CATEGORIES, template=svc.TEMPLATE)


@router.post("/entretien/{vid}/plan-type")
def apply_template(vid: int, request: Request, user: User = Depends(manager), db: Session = Depends(get_db)):
    added = svc.apply_template(db, owned(db, Vehicle, vid, user))
    db.commit()
    flash(request, f"{added} point(s) ajouté(s) au plan. Ajustez les intervalles d'après le carnet du constructeur."
          if added else "Le plan contient déjà tous les points du plan type.")
    return redirect(f"/entretien/{vid}#plan")


async def _item_values(request: Request) -> dict | None:
    form = await request.form()
    values = {"label": str(form.get("label", "")).strip()[:100], "interval_km": _interval(form.get("interval_km")),
              "interval_months": _interval(form.get("interval_months")), "base_km": _km(form.get("base_km")),
              "base_on": to_date(form.get("base_on"))}
    if not values["label"]:
        flash(request, "Donnez un nom au point d'entretien.", "error")
    elif not values["interval_km"] and not values["interval_months"]:
        flash(request, "Indiquez un intervalle en kilomètres, en mois, ou les deux.", "error")
    else:
        return values
    return None


@router.post("/entretien/{vid}/points")
async def add_item(vid: int, request: Request, user: User = Depends(manager), db: Session = Depends(get_db)):
    v = owned(db, Vehicle, vid, user)
    values = await _item_values(request)
    if values:
        db.add(MaintenanceItem(org_id=user.org_id, vehicle_id=v.id, **values))
        db.commit()
        flash(request, f"« {values['label']} » ajouté au plan.")
    return redirect(f"/entretien/{vid}#plan")


@router.post("/entretien/points/{iid}")
async def update_item(iid: int, request: Request, user: User = Depends(manager), db: Session = Depends(get_db)):
    item = owned(db, MaintenanceItem, iid, user)
    values = await _item_values(request)
    if values:
        for key, value in values.items():
            setattr(item, key, value)
        db.commit()
        flash(request, f"« {item.label} » mis à jour.")
    return redirect(f"/entretien/{item.vehicle_id}#plan")


@router.post("/entretien/points/{iid}/supprimer")
def delete_item(iid: int, request: Request, user: User = Depends(manager), db: Session = Depends(get_db)):
    item = owned(db, MaintenanceItem, iid, user)
    vid, label = item.vehicle_id, item.label
    db.delete(item)  # les interventions du carnet restent ; elles ne citent simplement plus ce point
    db.commit()
    flash(request, f"« {label} » retiré du plan.")
    return redirect(f"/entretien/{vid}#plan")


@router.post("/entretien/{vid}/interventions")
async def add_record(vid: int, request: Request, user: User = Depends(manager), db: Session = Depends(get_db)):
    v = owned(db, Vehicle, vid, user)
    form = await request.form()
    done_on, mileage = to_date(form.get("done_on")), _km(form.get("mileage"))
    ids = {int(x) for x in form.getlist("items") if str(x).isdigit()}
    items = [i for i in db.query(MaintenanceItem).filter_by(org_id=user.org_id, vehicle_id=v.id) if i.id in ids]
    title = str(form.get("title", "")).strip()[:200]
    cost = max(0.0, to_float(form.get("cost_ht")))
    if not done_on or done_on > now().date():
        flash(request, "Indiquez la date de l'intervention (aujourd'hui ou avant).", "error")
    elif not items and not title:
        flash(request, "Cochez au moins un point du plan, ou décrivez l'intervention.", "error")
    elif form.get("mileage") and mileage is None:
        flash(request, "Kilométrage incorrect.", "error")
    else:
        record = MaintenanceRecord(org_id=user.org_id, vehicle_id=v.id, done_on=done_on, mileage=mileage, title=title,
                                   garage=str(form.get("garage", "")).strip()[:120], cost_ht=cost,
                                   notes=str(form.get("notes", "")).strip(), items=items)
        db.add(record)
        if cost > 0 and form.get("to_costs"):
            category = str(form.get("category", "Entretien"))
            expense = Expense(org_id=user.org_id, vehicle_id=v.id, spent_on=done_on,
                              category=category if category in EXPENSE_CATEGORIES else "Entretien",
                              label=(record.summary + (f" · {record.garage}" if record.garage else ""))[:200], amount=cost)
            db.add(expense)
            db.flush()
            record.expense_id = expense.id
        db.commit()
        flash(request, "Intervention ajoutée au carnet" + (" et aux coûts." if record.expense_id else "."))
    return redirect(f"/entretien/{vid}#carnet")


@router.post("/entretien/interventions/{rid}/supprimer")
def delete_record(rid: int, request: Request, user: User = Depends(manager), db: Session = Depends(get_db)):
    record = owned(db, MaintenanceRecord, rid, user)
    vid = record.vehicle_id
    expense = db.get(Expense, record.expense_id) if record.expense_id else None
    db.delete(record)
    if expense:
        db.delete(expense)  # le coût reporté disparaît avec l'intervention
    db.commit()
    flash(request, "Intervention supprimée" + (" (et son coût)." if expense else "."))
    return redirect(f"/entretien/{vid}#carnet")


@router.post("/entretien/{vid}/releve")
async def add_reading(vid: int, request: Request, user: User = Depends(manager), db: Session = Depends(get_db)):
    v = owned(db, Vehicle, vid, user)
    form = await request.form()
    km, day = _km(form.get("mileage")), to_date(form.get("read_on")) or now().date()
    if km is None or day > now().date():
        flash(request, "Indiquez le kilométrage affiché au compteur.", "error")
    else:
        db.add(OdometerReading(org_id=user.org_id, vehicle_id=v.id, read_on=day, mileage=km))
        db.commit()
        flash(request, f"Relevé enregistré : {km:,} km.".replace(",", " "))
    return redirect("/entretien" if form.get("back") == "flotte" else f"/entretien/{vid}")
