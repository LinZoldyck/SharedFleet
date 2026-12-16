"""Locations : planning, création d'une location directe, contrat PDF, code d'accès, états des lieux."""
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session, selectinload

from ..db import get_db
from ..models import Booking, BookingCharge, Customer, User, Vehicle
from ..security import admin, current_user, manager
from ..services import bookings as svc
from ..services import email, extra_revenue, getaround, invoicing, media, pdf
from ..timeutil import now
from ..web import flash, owned, read_uploads, redirect, render, to_datetime, to_float, to_int

router = APIRouter()
PLANNING_DAYS = 14


def _planning(db: Session, org_id: int, vehicles: list[Vehicle], first_day=None) -> dict:
    """Bandeau de disponibilité sur 14 jours à partir de `first_day` (aujourd'hui par défaut), passé compris :
    position (en %) de chaque location sur la ligne du véhicule."""
    today = now().date()
    first_day = first_day or today
    start = datetime.combine(first_day, datetime.min.time())
    end = start + timedelta(days=PLANNING_DAYS)
    total = (end - start).total_seconds()
    rows = []
    for v in vehicles:
        found = svc.conflicts(db, org_id, v.id, start, end)
        bars = [{"b": b, "left": 100 * max(0, (b.starts_at - start).total_seconds()) / total,
                 "width": 100 * ((min(b.ends_at, end) - max(b.starts_at, start)).total_seconds()) / total}
                for b in sorted(found, key=lambda b: b.starts_at)]
        rows.append({"vehicle": v, "bars": bars})
    position = 100 * (now() - start).total_seconds() / total
    return {"rows": rows, "days": [start + timedelta(days=i) for i in range(PLANNING_DAYS)], "today": today,
            "now": position if 0 <= position <= 100 else None, "first": first_day,
            "last": first_day + timedelta(days=PLANNING_DAYS - 1),
            "prev": first_day - timedelta(days=PLANNING_DAYS), "next": first_day + timedelta(days=PLANNING_DAYS),
            "is_today": first_day == today}


@router.get("/locations")
def list_bookings(request: Request, f: str = "actives", debut: str = "", user: User = Depends(current_user),
                  db: Session = Depends(get_db)):
    q = (db.query(Booking).options(selectinload(Booking.vehicle), selectinload(Booking.customer), selectinload(Booking.charges))
         .filter_by(org_id=user.org_id))
    if f == "actives":  # d'après les dates : une location passée n'est plus « à venir », même sans état des lieux
        q = q.filter(Booking.status != "cancelled", Booking.ends_at >= now()).order_by(Booking.starts_at)
    elif f in ("direct", "getaround", "turo"):
        q = q.filter_by(source=f).order_by(Booking.starts_at.desc())
    else:
        q = q.order_by(Booking.starts_at.desc())
    vehicles = db.query(Vehicle).filter_by(org_id=user.org_id, active=True).order_by(Vehicle.name).all()
    first_day = to_datetime(debut + "T00:00").date() if to_datetime(debut + "T00:00") else None
    return render(request, "bookings.html", bookings=q.limit(200).all(), f=f,
                  planning=_planning(db, user.org_id, vehicles, first_day))


@router.get("/locations/nouvelle")
def new_booking(request: Request, customer_id: int = 0, user: User = Depends(manager), db: Session = Depends(get_db)):
    vehicles = db.query(Vehicle).filter_by(org_id=user.org_id, active=True).order_by(Vehicle.name).all()
    customers = db.query(Customer).filter_by(org_id=user.org_id, getaround_user_id=None).order_by(Customer.company_name, Customer.last_name).all()
    start = (now() + timedelta(days=1)).replace(hour=8, minute=0, second=0)
    return render(request, "booking_form.html", vehicles=vehicles, customers=customers, customer_id=customer_id,
                  start=start, end=start.replace(hour=18))


@router.post("/locations")
def create_booking(request: Request, vehicle_id: int = Form(), customer_id: int = Form(), starts_at: str = Form(),
                   ends_at: str = Form(), price_ht: str = Form(""), vat_rate: str = Form("20"), notes: str = Form(""),
                   deposit: str = Form(""), historical: str = Form(""), contract_ref: str = Form(""),
                   user: User = Depends(manager), db: Session = Depends(get_db)):
    vehicle, customer = owned(db, Vehicle, vehicle_id, user), owned(db, Customer, customer_id, user)
    start, end = to_datetime(starts_at), to_datetime(ends_at)
    is_history = historical == "on"
    if not start or not end or end <= start:
        flash(request, "Les dates sont invalides : le retour doit être après le départ.", "error")
        return redirect("/locations/nouvelle")
    if svc.starts_in_past(start) and not is_history:
        # Sinon le code d'accès partirait immédiatement pour une location déjà réalisée
        flash(request, "Le départ est dans le passé. S'il s'agit d'une location déjà réalisée, cochez « Location déjà "
                       "réalisée / reprise d'historique » : aucun code ne sera envoyé au client.", "error")
        return redirect("/locations/nouvelle")
    clash = svc.conflicts(db, user.org_id, vehicle.id, start, end)
    if clash:
        c = clash[0]
        flash(request, f"{vehicle.name} est déjà loué sur ce créneau ({c.reference}, du {c.starts_at:%d/%m %Hh%M} "
                       f"au {c.ends_at:%d/%m %Hh%M}).", "error")
        return redirect("/locations/nouvelle")
    b = Booking(org_id=user.org_id, vehicle_id=vehicle.id, customer_id=customer.id, source="direct", starts_at=start,
                ends_at=end, vat_rate=to_float(vat_rate, 20), notes=notes.strip(),
                deposit=to_float(deposit, vehicle.deposit) if deposit.strip() else vehicle.deposit)
    b.vehicle = vehicle
    b.price_ht = to_float(price_ht) if price_ht.strip() else round(vehicle.daily_rate * b.days, 2)
    b.km_included = vehicle.km_included * b.days
    if is_history:
        svc.mark_historical(b, contract_ref)
    else:
        b.access_code = svc.new_access_code(db)
    db.add(b)
    db.commit()
    if is_history:
        flash(request, f"Location {b.reference} enregistrée en reprise d'historique : aucun code d'accès, aucun SMS ni "
                       "e-mail, calendrier Getaround non modifié.")
        return redirect(f"/locations/{b.id}")
    flash(request, f"Location {b.reference} créée. Le contrat est prêt ; le code d'accès sera envoyé au client 30 minutes avant le départ.")
    skipped = getaround.calendar_skip_reason(user.org, b)
    if skipped and skipped != "option désactivée dans les réglages":
        flash(request, f"Créneau NON bloqué sur Getaround : {skipped}. Bloquez-le à la main dans l'espace propriétaire "
                       "Getaround pour éviter une double réservation.", "error")
    else:
        error = getaround.block_calendar(user.org, b)
        db.commit()  # période bloquée (ou erreur) mémorisée : la synchronisation réessaie en cas d'échec
        if error:
            flash(request, f"Le calendrier Getaround n'a pas pu être bloqué : {error} Nouvel essai automatique toutes les "
                           "5 minutes ; en attendant, bloquez le créneau à la main.", "error")
        elif not skipped:
            flash(request, "Créneau bloqué sur le calendrier Getaround.")
    return redirect(f"/locations/{b.id}")


@router.post("/locations/{bid}/modifier")
def update_booking(bid: int, request: Request, deposit: str = Form(""), contract_ref: str = Form(""),
                   user: User = Depends(manager), db: Session = Depends(get_db)):
    """Modifications sans effet sur le client : dépôt de garantie, n° de contrat d'origine."""
    b = owned(db, Booking, bid, user)
    if b.source != "direct":
        return redirect(f"/locations/{bid}")
    if deposit.strip():
        b.deposit = max(0.0, to_float(deposit, b.deposit))
    if b.historical:
        b.contract_ref = contract_ref.strip()[:60]
    db.commit()
    flash(request, "Location mise à jour.")
    return redirect(f"/locations/{bid}")


@router.post("/locations/{bid}/revenus")
def add_charge(bid: int, request: Request, kind: str = Form(), amount: str = Form(), label: str = Form(""),
               vat: str = Form(""), user: User = Depends(manager), db: Session = Depends(get_db)):
    """Revenu complémentaire saisi à la main (perçu en dehors du virement Getaround, ou facturé en direct)."""
    b = owned(db, Booking, bid, user)
    value, rate = to_float(amount, -1), to_float(vat, -1) if vat.strip() else extra_revenue.vat_for(user.org, kind)
    if kind not in extra_revenue.KINDS or value <= 0 or not 0 <= rate <= 100:
        flash(request, "Indiquez un type, un montant TTC positif et un taux de TVA entre 0 et 100.", "error")
        return redirect(f"/locations/{bid}#revenus")
    b.charges.append(BookingCharge(org_id=user.org_id, kind=kind, label=label.strip()[:200], amount_ttc=round(value, 2),
                                   vat_rate=rate, source="manual"))
    db.commit()
    flash(request, f"{extra_revenue.label(kind)} : {value:.2f} € TTC ajouté.".replace(".", ","))
    return redirect(f"/locations/{bid}#revenus")


@router.post("/locations/{bid}/revenus/{cid}/supprimer")
def delete_charge(bid: int, cid: int, request: Request, user: User = Depends(manager), db: Session = Depends(get_db)):
    c = owned(db, BookingCharge, cid, user)
    if c.booking_id == bid:
        db.delete(c)
        db.commit()
        flash(request, "Revenu complémentaire supprimé.")
    return redirect(f"/locations/{bid}#revenus")


@router.post("/locations/{bid}/supprimer")
def delete_booking(bid: int, request: Request, user: User = Depends(admin), db: Session = Depends(get_db)):
    """Suppression définitive d'une location directe (administrateurs). Rien n'est envoyé au client."""
    b = owned(db, Booking, bid, user)
    reference = b.reference
    try:
        warnings = svc.delete_direct(db, user.org, b, by=user.name)
    except svc.DeletionRefused as exc:
        flash(request, str(exc), "error")
        return redirect(f"/locations/{bid}")
    flash(request, f"Location {reference} supprimée définitivement, avec ses états des lieux et ses photos.")
    for w in warnings:
        flash(request, w, "error")
    return redirect("/locations")


@router.post("/locations/{bid}/historique")
def make_historical(bid: int, request: Request, contract_ref: str = Form(""), user: User = Depends(admin),
                    db: Session = Depends(get_db)):
    """Action administrateur : passer une location directe existante en reprise d'historique, sans rien envoyer."""
    b = owned(db, Booking, bid, user)
    if b.source != "direct":
        flash(request, "Seule une location directe peut être passée en reprise d'historique.", "error")
        return redirect(f"/locations/{bid}")
    svc.mark_historical(b, contract_ref)
    db.commit()
    flash(request, f"{b.reference} passée en reprise d'historique"
                   + (f" (contrat {b.contract_ref})" if b.contract_ref else "") + " : plus aucun envoi de code possible.")
    return redirect(f"/locations/{bid}")


@router.get("/locations/{bid}")
def booking_detail(bid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    b = owned(db, Booking, bid, user)
    return render(request, "booking_detail.html", b=b, lines=invoicing.booking_lines(b),
                  delete_blocker=svc.deletion_blocker(db, b),
                  provider=invoicing.PROVIDER_LABELS, code_history=svc.code_history(db, b),
                  email_on=email.enabled(user.org), channels=CHANNEL_LABELS,
                  settlement=svc.settlement(b) if b.source == "direct" else None,
                  extra_kinds=extra_revenue.KINDS, extra_label=extra_revenue.label,
                  extra_vat=lambda kind: extra_revenue.vat_for(user.org, kind), now=now(),
                  calendar_skip=getaround.calendar_skip_reason(user.org, b))


@router.get("/locations/{bid}/contrat.pdf")
def contract(bid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    b = owned(db, Booking, bid, user)
    return Response(pdf.contract_pdf(user.org, b), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{b.contract_filename}"', "Cache-Control": "no-store, max-age=0"})


CHANNEL_LABELS = {"sms": "SMS", "email": "e-mail"}


@router.post("/locations/{bid}/code")
def send_code(bid: int, request: Request, channel: str = Form("auto"), user: User = Depends(manager),
              db: Session = Depends(get_db)):
    b = owned(db, Booking, bid, user)
    if b.historical:
        flash(request, "Reprise d'historique : aucun code d'accès n'est envoyé pour cette location.", "error")
        return redirect(f"/locations/{bid}")
    results = svc.send_access_code(db, user.org, b, channels=(channel,) if channel in CHANNEL_LABELS else None)
    if not results:
        flash(request, "Aucun envoi possible : ajoutez un téléphone ou un e-mail au client, et activez un canal dans "
                       "Réglages → Envoi du code d'accès.", "error")
    for ch, outcome in results.items():
        target = b.customer.phone if ch == "sms" else b.customer.email
        if outcome == "ok":
            flash(request, f"Code d'accès envoyé par {CHANNEL_LABELS[ch]} ({target}).")
        else:
            flash(request, f"{CHANNEL_LABELS[ch].capitalize()} non envoyé à {target} : {outcome}", "error")
    return redirect(f"/locations/{bid}")


@router.post("/locations/{bid}/annuler")
def cancel(bid: int, request: Request, user: User = Depends(manager), db: Session = Depends(get_db)):
    b = owned(db, Booking, bid, user)
    if b.source != "direct":
        flash(request, f"Une location {b.platform_name} s'annule depuis {b.platform_name}.", "error")
        return redirect(f"/locations/{bid}")
    b.status = "cancelled"
    db.commit()
    error = None if b.historical else getaround.block_calendar(user.org, b, release=True)
    db.commit()
    flash(request, "Location annulée." + (f" Pensez à libérer le créneau sur Getaround ({error})." if error else ""))
    return redirect("/locations")


@router.post("/locations/{bid}/etat-des-lieux/{kind}")
async def staff_inspection(bid: int, kind: str, request: Request, mileage: str = Form(""), fuel_level: str = Form(""),
                           notes: str = Form(""), exterior: list[UploadFile] = File(default=[]),
                           interior: list[UploadFile] = File(default=[]), user: User = Depends(manager),
                           db: Session = Depends(get_db)):
    """État des lieux saisi par le loueur (remise des clés en main propre, ou correction)."""
    b = owned(db, Booking, bid, user)
    if kind not in ("checkin", "checkout"):
        return redirect(f"/locations/{bid}")
    try:
        svc.save_inspection(db, b, kind, to_int(mileage), to_int(fuel_level), notes,
                            await read_uploads(exterior), await read_uploads(interior))
        flash(request, "État des lieux enregistré.")
    except media.InvalidImage as exc:
        db.rollback()
        flash(request, str(exc), "error")
    return redirect(f"/locations/{bid}")


@router.post("/locations/{bid}/facturer")
def invoice_booking(bid: int, request: Request, user: User = Depends(manager), db: Session = Depends(get_db)):
    b = owned(db, Booking, bid, user)
    if b.source != "direct":
        flash(request, f"Les locations {b.platform_name} sont facturées par {b.platform_name}.", "error")
        return redirect(f"/locations/{bid}")
    try:
        inv = invoicing.create_invoice(db, user.org, b.customer, invoicing.booking_lines(b),
                                       f"Location {b.vehicle.name} — {b.reference}", booking=b)
        flash(request, f"Facture {inv.number or '(brouillon)'} créée.")
    except invoicing.InvoicingError as exc:
        flash(request, str(exc), "error")
    return redirect(f"/locations/{bid}")
