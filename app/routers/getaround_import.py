"""Imports JSON : locations Getaround (relevées dans l'espace propriétaire) et locations directes déjà réalisées."""
from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import User
from ..security import manager
from ..services import direct_import, turo_import
from ..services import getaround_import as imp
from ..services import getaround_money, settings
from ..web import render

router = APIRouter()
URL = "/locations/import-getaround"
DIRECT_URL = "/locations/import-directes"
TURO_URL = "/locations/import-turo"
MODULES = {"getaround": (imp, URL), "direct": (direct_import, DIRECT_URL), "turo": (turo_import, TURO_URL)}


def _page(request: Request, user: User, kind: str, text: str = "", rows=None, error: str = "", done: bool = False):
    module, url = MODULES[kind]
    return render(request, "getaround_import.html", kind=kind, url=url, turo_fee="%g" % turo_import.fee_rates(user.org)[0],
                  text=text, rows=rows, error=error, done=done, actions=imp.ACTIONS,
                  counts=imp.summary(rows) if rows else None, example=module.EXAMPLE,
                  with_insurance=settings.get(user.org, "getaround_include_insurance"),
                  extras_in_payout=settings.get(user.org, "getaround_extras_in_payout"),
                  fee_rate="%g" % getaround_money.rates(user.org)[0])


def _run(request: Request, user: User, db: Session, kind: str, payload: str, action: str):
    module = MODULES[kind][0]
    try:
        rows = module.plan(db, user.org, payload)
    except imp.ImportDataError as exc:
        return _page(request, user, kind, payload, error=str(exc))
    if action == "import":
        module.apply(db, user.org, rows)
    return _page(request, user, kind, payload, rows=rows, done=action == "import")


@router.get(URL)
def import_page(request: Request, user: User = Depends(manager)):
    return _page(request, user, "getaround")


@router.post(URL)
def import_run(request: Request, payload: str = Form(""), action: str = Form("preview"), user: User = Depends(manager),
               db: Session = Depends(get_db)):
    return _run(request, user, db, "getaround", payload, action)


@router.get(DIRECT_URL)
def direct_import_page(request: Request, user: User = Depends(manager)):
    return _page(request, user, "direct")


@router.post(DIRECT_URL)
def direct_import_run(request: Request, payload: str = Form(""), action: str = Form("preview"),
                      user: User = Depends(manager), db: Session = Depends(get_db)):
    return _run(request, user, db, "direct", payload, action)


@router.get(TURO_URL)
def turo_import_page(request: Request, user: User = Depends(manager)):
    return _page(request, user, "turo")


@router.post(TURO_URL)
async def turo_import_run(request: Request, payload: str = Form(""), action: str = Form("preview"),
                          fichier: UploadFile | None = File(None), user: User = Depends(manager),
                          db: Session = Depends(get_db)):
    if fichier is not None and fichier.filename:
        raw = await fichier.read(5_000_001)
        if len(raw) > 5_000_000:
            return _page(request, user, "turo", error="Fichier trop volumineux (5 Mo au plus).")
        payload = raw.decode("utf-8-sig", errors="replace")
    return _run(request, user, db, "turo", payload, action)
