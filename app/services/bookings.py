"""Règles métier des locations directes : conflits de planning, code d'accès client, SMS."""
import secrets
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from .. import config
from ..models import Booking, EventLog, Organization
from ..timeutil import now
from . import settings
from .sms import send_sms

ACTIVE = ("confirmed", "in_progress")


def conflicts(db: Session, org_id: int, vehicle_id: int, start: datetime, end: datetime,
              exclude_id: int | None = None) -> list[Booking]:
    q = db.query(Booking).filter(Booking.org_id == org_id, Booking.vehicle_id == vehicle_id,
                                 Booking.status != "cancelled", Booking.starts_at < end, Booking.ends_at > start)
    if exclude_id:
        q = q.filter(Booking.id != exclude_id)
    return q.all()


def new_access_code(db: Session) -> str:
    """Code aléatoire à 6 chiffres, unique parmi les locations encore actives."""
    while True:
        code = f"{secrets.randbelow(10**6):06d}"
        if not db.query(Booking).filter(Booking.access_code == code, Booking.status.in_(ACTIVE)).first():
            return code


def _code_email(org: Organization, booking: Booking):
    """E-mail du code d'accès. Le code du Master Lock n'y figure jamais : il n'est montré qu'une fois le code saisi."""
    from html import escape

    from . import email

    v, c = booking.vehicle, booking.customer
    when = f"{booking.starts_at:%d/%m/%Y à %Hh%M}"
    url = f"{config.BASE_URL}/acces"
    link = f"{url}?code={booking.access_code}"  # code pré-rempli : le client n'a plus qu'à valider
    hello = f"Bonjour {c.first_name}," if c.first_name else "Bonjour,"
    lines = [hello, "", f"Votre location du {v.brand} {v.model} ({v.plate}) commence le {when}.".replace("  ", " "), "",
             f"Votre code d'accès : {booking.access_code}", "",
             f"1. Ouvrez ce lien sur votre téléphone : {link}",
             "   (ou ouvrez " + url + " et saisissez le code).",
             "2. Le code de la boîte à clés s'affiche : récupérez les clés.",
             "3. Faites l'état des lieux de départ (photos, kilométrage, carburant).", ""]
    if v.address:
        lines += [f"Adresse de prise en charge : {v.address}", ""]
    lines += [f"Retour prévu le {booking.ends_at:%d/%m/%Y à %Hh%M}.", f"Le code est valable à partir de {config.SMS_LEAD_MINUTES} minutes avant le départ.",
              "", "Bonne route,", settings.get(org, "company_name") or org.name]
    e = escape
    html = f"""<!doctype html><html lang="fr"><body style="margin:0;background:#f6f7fb;font-family:Arial,Helvetica,sans-serif;color:#0f172a">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:520px;background:#ffffff;border:1px solid #e6e8ef;border-radius:14px">
<tr><td style="padding:24px 24px 8px">{{{{logo}}}}<div style="font-weight:bold;font-size:15px;margin-top:6px">{e(settings.get(org, "company_name") or org.name)}</div></td></tr>
<tr><td style="padding:8px 24px">
<p style="margin:0 0 12px">{e(hello)}</p>
<p style="margin:0 0 16px">Votre location du <b>{e(f"{v.brand} {v.model}".strip() or v.name)}</b> ({e(v.plate)}) commence le <b>{e(when)}</b>.</p>
<div style="font-size:13px;color:#64748b;margin-bottom:6px">Votre code d'accès</div>
<div style="font-family:Courier New,monospace;font-size:34px;font-weight:bold;letter-spacing:8px;text-align:center;background:#eef2ff;color:#4f46e5;border-radius:12px;padding:16px 8px">{e(booking.access_code)}</div>
<table role="presentation" cellpadding="0" cellspacing="0" align="center" style="margin:20px auto 8px"><tr>
<td align="center" bgcolor="#4f46e5" style="background:#4f46e5;border-radius:12px"><a href="{e(link)}" target="_blank" style="display:block;padding:13px 22px;color:#ffffff;text-decoration:none;font-weight:bold;font-size:16px;border-radius:12px">Accéder à ma location</a></td>
</tr></table>
<p style="text-align:center;margin:0 0 20px;font-size:13px;color:#64748b">Le bouton ne fonctionne pas ? Ouvrez ce lien :<br><a href="{e(link)}" target="_blank" style="color:#4f46e5;text-decoration:underline;word-break:break-all">{e(url)}</a></p>
<ol style="padding-left:20px;margin:0 0 16px;line-height:1.6">
<li>Saisissez le code sur la page de votre location.</li><li>Le code de la boîte à clés s'affiche : récupérez les clés.</li>
<li>Faites l'état des lieux de départ (photos, kilométrage, carburant).</li></ol>
{f'<p style="margin:0 0 8px"><b>Adresse :</b> {e(v.address)}</p>' if v.address else ''}
<p style="margin:0 0 8px"><b>Retour prévu :</b> {e(f"{booking.ends_at:%d/%m/%Y à %Hh%M}")}</p>
</td></tr>
<tr><td style="padding:12px 24px 24px;font-size:12px;color:#64748b">Le code est valable à partir de {config.SMS_LEAD_MINUTES} minutes avant le départ. Ne le partagez pas.</td></tr>
</table></td></tr></table></body></html>"""
    return email.build(org, c.email, c.person, f"Votre code d'accès — location du {when}", "\n".join(lines), html)


def send_access_code(db: Session, org: Organization, booking: Booking, channels: tuple[str, ...] | None = None) -> dict[str, str]:
    """Envoie le code par SMS et/ou e-mail selon les réglages et les coordonnées du client.

    Retourne {canal: "ok" | raison de l'échec}. Un canal non configuré ou sans coordonnée est absent du résultat.
    La location est marquée « code envoyé » dès qu'un canal a réussi.
    """
    from . import email

    c = booking.customer
    if not c or booking.historical or booking.source != "direct":
        return {}  # reprise d'historique / location Getaround : jamais de code envoyé
    if channels is None:
        channels = tuple(ch for ch in ("sms", "email") if settings.get(org, f"code_by_{ch}"))
    if not booking.access_code:
        booking.access_code = new_access_code(db)
    results: dict[str, str] = {}
    if "sms" in channels and c.phone:
        text = (f"{org.name} : votre location du {booking.vehicle.name} commence le "
                f"{booking.starts_at:%d/%m à %Hh%M}. Code d'accès : {booking.access_code}. "
                f"Récupérez les clés et faites l'état des lieux ici : {config.BASE_URL}/acces")
        results["sms"] = "ok" if send_sms(org, c.phone, text) else "échec de l'envoi"
    if "email" in channels and email.enabled(org) and email.looks_valid(c.email):
        try:
            email.send(org, _code_email(org, booking))
            results["email"] = "ok"
        except email.EmailError as exc:
            results["email"] = str(exc)
    for channel, outcome in results.items():
        db.add(EventLog(org_id=org.id, kind="access_code", key=f"booking:{booking.id}",
                        detail=f"{channel}|{outcome}|{c.phone if channel == 'sms' else c.email}"))
    if "ok" in results.values():
        booking.code_sent_at = now()
    db.commit()
    return results


def code_history(db: Session, booking: Booking) -> list[dict]:
    """Historique des envois du code (le plus récent d'abord)."""
    rows = db.query(EventLog).filter_by(org_id=booking.org_id, kind="access_code", key=f"booking:{booking.id}") \
        .order_by(EventLog.id.desc()).limit(10).all()
    out = []
    for r in rows:
        channel, outcome, target = (r.detail.split("|", 2) + ["", ""])[:3]
        out.append({"channel": channel, "ok": outcome == "ok", "error": "" if outcome == "ok" else outcome, "to": target, "at": r.created_at})
    return out


def due_for_code(db: Session) -> list[Booking]:
    """Locations directes dont le début est dans moins de SMS_LEAD_MINUTES et dont le code n'est pas parti."""
    t = now()
    return db.query(Booking).filter(
        Booking.source == "direct", Booking.status == "confirmed", Booking.code_sent_at.is_(None),
        Booking.historical.is_(False), Booking.access_code.is_not(None),
        Booking.starts_at <= t + timedelta(minutes=config.SMS_LEAD_MINUTES), Booking.ends_at > t).all()


def find_by_code(db: Session, code: str) -> Booking | None:
    """Location correspondant au code saisi par le client, si le code est dans sa fenêtre de validité."""
    code = "".join(c for c in code if c.isdigit())
    if len(code) != 6:
        return None
    b = db.query(Booking).filter(Booking.access_code == code, Booking.source == "direct",
                                 Booking.status.in_(ACTIVE)).first()
    if not b:
        return None
    t = now()
    opens = b.starts_at - timedelta(minutes=config.SMS_LEAD_MINUTES)
    closes = b.ends_at + timedelta(hours=config.ACCESS_GRACE_HOURS)
    return b if opens <= t <= closes else None


def save_inspection(db: Session, booking: Booking, kind: str, mileage: int | None, fuel_level: int | None,
                    notes: str, exterior: list, interior: list):
    """Enregistre un état des lieux (départ ou retour) avec ses photos et fait avancer le statut de la location.

    Chaque photo est soit des octets, soit un couple (octets, intitulé de la prise de vue)."""
    from ..models import Inspection, Photo
    from . import media

    inspection = booking.inspection(kind)
    if not inspection:
        inspection = Inspection(booking=booking, kind=kind)
        db.add(inspection)
    inspection.mileage, inspection.fuel_level, inspection.notes = mileage, fuel_level, notes.strip()
    inspection.created_at = now()
    for category, files in (("exterior", exterior), ("interior", interior)):
        for item in files:
            data, label = item if isinstance(item, tuple) else (item, "")
            path = media.save_image(booking.org_id, f"photos/location_{booking.id}", data)
            inspection.photos.append(Photo(category=category, path=path, label=label))
    booking.status = "in_progress" if kind == "checkin" else "completed"
    db.commit()
    return inspection


PAST_START_GRACE_MINUTES = 15  # un départ « à l'instant » reste possible sans cocher la reprise d'historique


def starts_in_past(start: datetime) -> bool:
    return start < now() - timedelta(minutes=PAST_START_GRACE_MINUTES)


def mark_historical(booking: Booking, contract_ref: str) -> None:
    """Passe une location directe en reprise d'historique, sans rien envoyer à personne.

    Le code d'accès est retiré : plus aucun envoi automatique possible et la page client n'est plus accessible.
    """
    booking.historical = True
    booking.contract_ref = contract_ref.strip()[:60]
    booking.access_code = None


def settlement(b: Booking) -> dict | None:
    """Décompte de fin de location (km supplémentaires, carburant), à partir des états des lieux.

    Convention : montant positif = dû par le client, négatif = à lui rembourser. Les montants sont donnés HT (pour la
    facture) et TTC (ce que voit le client) au taux de TVA de la location. Retourne None tant qu'il manque un état des lieux.
    """
    cin, cout = b.inspection("checkin"), b.inspection("checkout")
    if not cin or not cout or b.source != "direct":  # plateformes : décompte fait et facturé par la plateforme
        return None
    v, vat = b.vehicle, 1 + (b.vat_rate or 0) / 100
    out = {"km": None, "fuel": None, "total_ht": 0.0, "total_ttc": 0.0}
    if cin.mileage is not None and cout.mileage is not None:
        driven = max(0, cout.mileage - cin.mileage)
        extra = max(0, driven - b.km_included) if b.km_included else 0
        ht = round(extra * v.extra_km_price, 2)
        out["km"] = {"driven": driven, "included": b.km_included, "extra": extra, "unit_ht": v.extra_km_price,
                     "ht": ht, "ttc": round(ht * vat, 2)}
        out["total_ht"] += ht
    if cin.fuel_level is not None and cout.fuel_level is not None:
        diff = cin.fuel_level - cout.fuel_level  # > 0 : rendu avec moins de carburant
        priced = bool(v.fuel_tank_liters and v.fuel_price)
        liters = round(abs(diff) * v.fuel_tank_liters / 100, 1) if priced else None
        ttc = round((liters or 0) * v.fuel_price, 2) * (1 if diff > 0 else -1) if priced and diff else 0.0
        ht = round(ttc / vat, 2)
        out["fuel"] = {"start": cin.fuel_level, "end": cout.fuel_level, "diff": diff, "liters": liters,
                       "price_ttc": v.fuel_price, "priced": priced, "ht": ht, "ttc": ttc}
        out["total_ht"] += ht
    out["total_ht"] = round(out["total_ht"], 2)
    out["total_ttc"] = round(sum(part["ttc"] for part in (out["km"], out["fuel"]) if part), 2)
    return out


class DeletionRefused(Exception):
    pass


def deletion_blocker(db: Session, booking: Booking) -> str | None:
    """Raison pour laquelle la location ne peut pas être supprimée (None = suppression possible)."""
    from ..models import Fine, Invoice

    if booking.source != "direct":
        return "Seules les locations directes peuvent être supprimées : une location Getaround s'annule sur Getaround."
    invoices = db.query(Invoice).filter_by(booking_id=booking.id).all()
    if invoices:
        return (f"Cette location est facturée ({', '.join(i.number or 'brouillon' for i in invoices)}) : une facture ne "
                "doit pas perdre sa location. Annulez plutôt la location.")
    fines = db.query(Fine).filter_by(booking_id=booking.id).count()
    if fines:
        return (f"{fines} contravention(s) sont rattachées à cette location : la supprimer ferait perdre le conducteur "
                "à désigner. Rattachez-les ailleurs ou annulez plutôt la location.")
    return None


def delete_direct(db: Session, org: Organization, booking: Booking, by: str) -> list[str]:
    """Supprime définitivement une location directe, ses états des lieux et ses photos. N'envoie rien au client.

    Retourne des avertissements à afficher (ex. créneau Getaround à libérer à la main).
    """
    from pathlib import Path

    from ..models import Message
    from . import getaround, media

    reason = deletion_blocker(db, booking)
    if reason:
        raise DeletionRefused(reason)
    warnings = []
    if not booking.historical and booking.status != "cancelled" and booking.ends_at > now():
        error = getaround.block_calendar(org, booking, release=True)  # libère le créneau bloqué à la création
        if error:
            warnings.append(f"Le créneau n'a pas pu être libéré sur Getaround ({error}) : libérez-le à la main.")
    files = [media.absolute(ph.path) for i in booking.inspections for ph in i.photos]
    c = booking.customer
    db.add(EventLog(org_id=org.id, kind="booking_deleted", key=str(booking.id), detail=(
        f"{booking.reference} supprimée par {by} — {booking.vehicle.label}, {booking.starts_at:%d/%m/%Y %Hh%M} → "
        f"{booking.ends_at:%d/%m/%Y %Hh%M}, client {c.label if c else '—'}, {booking.price_ht:.2f} € HT"
        + (f", contrat {booking.contract_ref}" if booking.contract_ref else ""))))
    db.query(EventLog).filter_by(org_id=org.id, kind="access_code", key=f"booking:{booking.id}").delete()
    db.query(Message).filter_by(booking_id=booking.id).delete()
    db.delete(booking)  # états des lieux et photos suivent (cascade)
    db.commit()
    for path in files:  # fichiers effacés seulement une fois la suppression enregistrée
        if path:
            path.unlink(missing_ok=True)
            try:
                Path(path).parent.rmdir()  # dossier de la location, s'il est vide
            except OSError:
                pass
    return warnings
