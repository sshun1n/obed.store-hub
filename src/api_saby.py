"""СБИС по дню поставки: что сделано в кабинете по нашим точкам и действия по следующему шагу.

/api/v1/saby/status, /refresh (чтение кабинета), /day (сводка из кэша),
/registry (реестр 1С), /settings, /action (создать и провести, фоном),
/sign/prepare и /sign/send (подпись в браузере), /check-transport.
Читать могут все, менять — только админ.
"""
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional

from pydantic import BaseModel, Field

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy.orm import Session, joinedload

from src import auth, database, saby_actions, saby_client, saby_sync, sheet_sync, upd_registry
from src.api_lavka import format_range, short_address
from src.database import get_db

router = APIRouter(prefix="/saby", tags=["СБИС"])

MAX_REGISTRY = 5 * 1024 * 1024


def _local(moment: Optional[datetime]) -> Optional[str]:
    """Время из базы (UTC) — в местное, как его видит человек."""
    if moment is None:
        return None
    return moment.replace(tzinfo=timezone.utc).astimezone(sheet_sync.LOCAL_TZ).replace(tzinfo=None).isoformat(timespec="minutes")


def _money(value) -> Optional[float]:
    return None if value is None else float(Decimal(value).quantize(Decimal("0.01")))


@router.get("/status")
def saby_status(user=Depends(auth.get_current_user)):
    return {"configured": saby_client.configured(), "progress": saby_sync.progress()}


def _task(source: str, page: str, p: Dict) -> Dict:
    result = p.get("result") or {}
    return {**p, "source": source, "page": page,
            "counts": {"done": len(result.get("done") or []), "errors": len(result.get("errors") or {}),
                       "skipped": len(result.get("skipped") or [])}}


@router.get("/tasks")
def saby_tasks(user=Depends(auth.get_current_user)):
    """Операции с кабинетом для окошка хода: Лавка и Самокат. Видят все — это только ход."""
    from src import samokat_saby
    return {"tasks": [_task("lavka", "/saby", saby_sync.progress()),
                      _task("samokat", "/samokat-saby", samokat_saby.progress())]}


@router.post("/refresh")
def saby_refresh(day: date, user=Depends(auth.get_current_user)):
    """Прочитать кабинет за день. Только чтение, поэтому кнопка доступна всем."""
    if not saby_client.configured():
        raise HTTPException(status_code=400, detail="Не заданы SABY_LOGIN и SABY_PASSWORD в .env сервера")
    if not saby_sync.start(day):
        raise HTTPException(status_code=409, detail="Чтение СБИС уже идёт, дождитесь его окончания")
    return {"started": True}


def _doc(row: Optional[database.SabyDoc]) -> Optional[Dict]:
    if row is None:
        return None
    kinds = set((row.attachments or "").split(","))
    return {"id": row.saby_id, "number": row.number, "date": row.doc_date.isoformat() if row.doc_date else None,
            "state": row.state, "link": row.link, "amount": _money(row.amount),
            "accepted": "АктПриемки" in kinds, "upd_sent": "УпдСчфДоп" in kinds,
            "checked_at": _local(row.checked_at)}


@router.get("/day")
def saby_day(day: date, db: Session = Depends(get_db), user=Depends(auth.get_current_user)):
    settings = saby_actions.get_settings(db)
    orders = (db.query(database.LavkaOrder).options(joinedload(database.LavkaOrder.point))
              .filter(database.LavkaOrder.delivery_date == day).all())
    docs = db.query(database.SabyDoc).filter(database.SabyDoc.delivery_date == day).all()
    by_kind: Dict[str, Dict[str, database.SabyDoc]] = {"order": {}, "shipment": {}, "waybill": {}}
    for d in docs:
        if d.kind in by_kind and d.order_no and d.ours:
            # Удалённую в кабинете ЭТрН не показываем вовсе: точка снова ждёт накладную.
            # Удалённый документ не заслоняет живой с тем же номером заказа
            if d.state == "Удалён" and (d.kind == "waybill" or d.order_no in by_kind[d.kind]):
                continue
            by_kind[d.kind][d.order_no] = d
    registry = upd_registry.rows_for(db, day, upd_registry.LAVKA_INN)
    free = list(registry)

    weights, unknown_weight = saby_actions.cargo_weights(db, orders, settings.bag_weight_kg)
    points = []
    for o in sorted(orders, key=lambda x: (x.point.address or x.point.name or "")):
        shipment = by_kind["shipment"].get(o.order_no)
        # Строку реестра ищем сначала по номеру реализации — он и есть номер из 1С,
        # затем по адресу, как в ka-webapp. Сумма — только проверка
        row = None
        if shipment and shipment.number:
            row = next((r for r in free if r.number == shipment.number), None)
        if row is None:
            row = next((r for r in free if upd_registry.same_address(o.point.address or "", r.address or "")), None)
        if row is not None:
            free.remove(row)
        gross = Decimal(o.total_gross or 0)
        reg = None
        if row is not None:
            reg = {"number": row.number, "amount": _money(row.amount),
                   "sum_ok": abs(Decimal(row.amount) - gross) < Decimal("0.05"),
                   "number_ok": (shipment.number == row.number) if shipment and shipment.number else None}
        order_doc = by_kind["order"].get(o.order_no)
        # Проведена — только когда заказ утверждён. Реализация ушла, а заказ нет — ждёт утверждения
        processed = bool(order_doc and order_doc.state in saby_client.FINISHED)
        sent = bool(shipment and shipment.state and shipment.state not in (saby_actions.DRAFT, "Удалён"))
        points.append({
            "processed": processed, "needs_approval": sent and not processed,
            "order_no": o.order_no, "point": o.point.name, "address": o.point.address,
            "address_short": short_address(o.point.address or ""), "gross": _money(gross),
            "quantity": o.total_quantity,
            "weight_kg": float(weights.get(o.order_no, 0)),
            "order": _doc(by_kind["order"].get(o.order_no)),
            "shipment": _doc(shipment),
            "waybill": _doc(by_kind["waybill"].get(o.order_no)),
            "registry": reg,
        })

    # Старый реестр без контрагента: строки точек Самоката этого дня — не «лишние», их показывает
    # страница Самоката. В новом строки Самоката сюда не попадают вовсе
    free_old = [r for r in free if r.buyer_inn is None]
    free = [r for r in free if r.buyer_inn is not None]
    samokat = (db.query(database.SamokatOrder).options(joinedload(database.SamokatOrder.point))
               .filter(database.SamokatOrder.delivery_date == day).all())
    if samokat:
        numbers = {o.shipment_number for o in samokat if o.shipment_number}
        addresses = [o.point.address for o in samokat if o.point and o.point.address]
        free_old = [r for r in free_old if r.number not in numbers
                    and not any(upd_registry.same_address(a, r.address or "") for a in addresses)]
    free += free_old

    transport = [{**_doc(d), "party": d.party, "cargo": d.cargo,
                  "waybills": sum(1 for w in docs if w.kind == "waybill" and w.parent_id == d.saby_id
                                  and w.state != "Удалён")}
                 for d in docs if d.kind == "transport" and d.ours and d.state != "Удалён"]
    checked = max((d.checked_at for d in docs if not d.kind.startswith("sm_")), default=None)
    ours_transport = next((d for d in sorted(docs, key=lambda x: -x.id)
                           if d.kind == "transport" and d.ours and d.state != "Удалён"), None)
    waiting = ours_transport is not None and ours_transport in saby_actions.waiting_transports(db)
    carriers = [{"id": c.id, "name": c.name} for c in db.query(database.Carrier)
                .filter(database.Carrier.is_active.is_(True)).order_by(database.Carrier.name)]
    draft_waybills = [d.order_no for d in docs if d.kind == "waybill" and d.ours and d.state == saby_actions.DRAFT]
    n = len(points)
    return {
        "day": day.isoformat(), "label": format_range(day, day),
        "configured": saby_client.configured(),
        "checked_at": _local(checked),   # в базе UTC, показываем московское
        "points": points,
        "transport": transport,
        "registry_free": [{"number": r.number, "amount": _money(r.amount), "address": r.address} for r in free],
        "registry_rows": len(registry),
        "is_admin": getattr(user, "role", "") == "admin",
        "settings": {"hide_split_shipments": bool(settings.hide_split_shipments),
                     "hide_split_transport": bool(settings.hide_split_transport),
                     "hide_split_waybills": bool(settings.hide_split_waybills),
                     "poll_minutes": settings.poll_minutes or 20,
                     "sync_summary": saby_actions.sync_summary(settings),
                     "sync_last_at": settings.sync_last_at.isoformat(timespec="minutes") if settings.sync_last_at else None},
        "carriers": carriers,
        "last_carrier_id": settings.last_carrier_id,
        "our_transport": None if ours_transport is None else {
            **_doc(ours_transport), "party": ours_transport.party, "carrier_id": ours_transport.carrier_id,
            "created_by_app": bool(ours_transport.created_by_app),
            "draft": ours_transport.state == saby_actions.DRAFT,
            "signed_by_carrier": ours_transport.state in saby_client.FINISHED,
            "waiting": waiting,
            "next_check_at": _local(ours_transport.next_check_at) if waiting else None,
        },
        "draft_waybills": draft_waybills,
        "upd_ready": [d.order_no for d in docs if d.kind == "shipment" and d.ours and d.order_no
                      and saby_actions.upd_ready(d)],
        "upd_deadline": (day + timedelta(days=saby_actions.UPD_DEADLINE_DAYS)).isoformat(),
        "weight_kg": float(sum(weights.values())),
        "unknown_weight": unknown_weight,
        "stats": {
            "points": n,
            "orders": sum(1 for p in points if p["order"]),
            "shipments": sum(1 for p in points if p["shipment"]),
            "waybills": sum(1 for p in points if p["waybill"]),
            "accepted": sum(1 for p in points if p["shipment"] and p["shipment"]["accepted"]),
            "upd_sent": sum(1 for p in points if p["shipment"] and p["shipment"]["upd_sent"]),
            "registry": sum(1 for p in points if p["registry"]),
        },
    }


@router.post("/registry")
async def saby_registry(file: UploadFile = File(...), db: Session = Depends(get_db), admin=Depends(auth.admin_only)):
    """Реестр реализаций из 1С. Заменяет строки целиком по датам, которые есть в файле."""
    content = await file.read(MAX_REGISTRY + 1)
    if len(content) > MAX_REGISTRY:
        raise HTTPException(status_code=400, detail="Файл больше 5 МБ — это не реестр")
    try:
        rows = upd_registry.parse_registry(content)
    except upd_registry.RegistryError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    days = sorted({r.day for r in rows})
    # Общий реестр с колонкой «Контрагент»: строка — покупателю с тем же «Наименованием в 1С»,
    # строки остальных контрагентов не нужны. В старом реестре контрагента нет — как раньше
    with_party = any(r.party for r in rows)
    entities = [e for e in db.query(database.LegalEntity)
                .filter(database.LegalEntity.role == "buyer", database.LegalEntity.is_active.is_(True)) if e.name_1c]
    buyers = {upd_registry.party_key(e.name_1c): e.inn for e in entities}
    buyer_names = {e.inn: e.name for e in entities}
    # «Ответственный»: наши накладные или кондитерки (её заказы Лавки — на те же точки)
    settings = registry_settings(db)
    ours = {upd_registry.party_key(n) for n in _lines(settings.responsibles)}
    with_resp = bool(ours) and any(r.responsible for r in rows)
    if with_party and not buyers:
        raise HTTPException(status_code=400, detail="В реестре есть «Контрагент», а у покупателей в «Юрлицах» "
                                                    "не заполнено «Наименование в 1С» — не понять, чьи строки")
    # Реестр общий для Лавки и Самоката, а 1С выгружает его кусками: файл заменяет только
    # свои строки (день + номер). Раньше он стирал день целиком, и файл Самоката за 12.11
    # удалил строки Лавки за тот же день. Строки чужих контрагентов тоже убираем:
    # старый реестр мог их загрузить, а по адресу они путаются с нашими точками
    kept, skipped, groups = 0, {}, {}
    for r in rows:
        db.query(database.UpdRow).filter(database.UpdRow.day == r.day,
                                         database.UpdRow.number == r.number).delete(synchronize_session=False)
        inn = buyers.get(upd_registry.party_key(r.party)) if with_party else None
        if with_party and inn is None:
            verdict = "контрагент не наш"
        elif with_resp and upd_registry.party_key(r.responsible) not in ours:
            verdict = "не наш ответственный"
        else:
            verdict = ""
        group = groups.setdefault((r.party, r.responsible), {
            "party": r.party, "responsible": r.responsible, "rows": 0,
            "to": buyer_names.get(inn, "по адресу") if not verdict else None, "skip": verdict or None})
        group["rows"] += 1
        if verdict:
            label = r.party or "без контрагента"
            skipped[label] = skipped.get(label, 0) + 1
            continue
        db.add(database.UpdRow(day=r.day, number=r.number, amount=r.amount, address=r.address[:300] or None,
                               buyer_inn=inn))
        kept += 1
    settings.last_upload = json.dumps({
        "at": datetime.utcnow().isoformat(timespec="minutes"), "label": format_range(days[0], days[-1]),
        "kept": kept, "total": len(rows), "with_responsible": any(r.responsible for r in rows),
        "groups": sorted(groups.values(), key=lambda g: (g["skip"] is not None, g["party"], g["responsible"]))},
        ensure_ascii=False)
    db.commit()
    return {"rows": kept, "days": [d.isoformat() for d in days],
            "label": format_range(days[0], days[-1]),
            "skipped": [{"party": k, "rows": v} for k, v in sorted(skipped.items())]}


# --- Настройка реестра (админ-панель) ---

def _lines(text: Optional[str]) -> List[str]:
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def registry_settings(db) -> database.RegistrySettings:
    row = db.get(database.RegistrySettings, 1)
    if row is None:
        row = database.RegistrySettings(id=1)
        db.add(row)
        db.flush()
    return row


def _registry_out(db) -> Dict:
    row = registry_settings(db)
    last = json.loads(row.last_upload) if row.last_upload else None
    if last and last.get("at"):
        last["at"] = _local(datetime.fromisoformat(last["at"]))
    buyers = [{"name": e.name, "name_1c": e.name_1c} for e in db.query(database.LegalEntity)
              .filter(database.LegalEntity.role == "buyer", database.LegalEntity.is_active.is_(True))
              .order_by(database.LegalEntity.id)]
    return {"responsibles": _lines(row.responsibles), "buyers": buyers, "last": last}


class RegistryIn(BaseModel):
    responsibles: List[str] = Field(default_factory=list, max_length=50)


@router.get("/registry-settings")
def registry_settings_get(db: Session = Depends(get_db), admin=Depends(auth.admin_only)):
    out = _registry_out(db)
    db.commit()
    return out


@router.put("/registry-settings")
def registry_settings_put(data: RegistryIn, db: Session = Depends(get_db), admin=Depends(auth.admin_only)):
    names, seen = [], set()
    for name in data.responsibles:
        name = " ".join(name.split())[:150]
        if name and upd_registry.party_key(name) not in seen:
            seen.add(upd_registry.party_key(name))
            names.append(name)
    registry_settings(db).responsibles = "\n".join(names) or None
    db.commit()
    return _registry_out(db)


# --- Настройки ---

class SettingsIn(BaseModel):
    """Настройки страницы СБИС (Лавки или Самоката): кнопки, погрузка, груз, машина."""
    hide_split_shipments: bool = False
    hide_split_transport: bool = False
    hide_split_waybills: bool = False
    hide_check: bool = False
    pickup_address: str = Field(..., min_length=5, max_length=300)
    pickup_time: str = Field(..., pattern=r"^\d{2}:\d{2}$")
    departure_time: str = Field(..., pattern=r"^\d{2}:\d{2}$")
    unload_time: str = Field(..., pattern=r"^\d{2}:\d{2}$")
    cargo_name: str = Field(..., min_length=2, max_length=150)
    cargo_state: str = Field(..., min_length=2, max_length=200)
    bag_weight_kg: float = Field(..., ge=0, le=20)
    place_volume_m3: float = Field(..., gt=0, le=5)
    bag_length_cm: int = Field(..., gt=0, le=300)
    bag_width_cm: int = Field(..., gt=0, le=300)
    bag_height_cm: int = Field(..., gt=0, le=300)
    temp_min: int = Field(..., ge=-30, le=30)
    temp_max: int = Field(..., ge=-30, le=30)
    sanitary_norms: str = Field(..., max_length=150)
    vehicle_type: str = Field(..., max_length=60)
    body_type: str = Field(..., max_length=60)
    loading_type: str = Field(..., max_length=60)
    capacity_t: float = Field(..., gt=0, le=60)
    volume_m3: float = Field(..., gt=0, le=200)


def _scope(scope: str) -> str:
    if scope not in saby_actions.SETTINGS_IDS:
        raise HTTPException(status_code=400, detail="Неизвестная страница настроек")
    return scope


@router.get("/settings")
def saby_settings_get(scope: str = "lavka", db: Session = Depends(get_db), admin=Depends(auth.admin_only)):
    row = saby_actions.get_settings(db, _scope(scope))
    return {key: getattr(row, key) for key in SettingsIn.model_fields}


@router.put("/settings")
def saby_settings_put(data: SettingsIn, scope: str = "lavka", db: Session = Depends(get_db),
                      admin=Depends(auth.admin_only)):
    if data.temp_min > data.temp_max:
        raise HTTPException(status_code=400, detail="Нижняя граница температуры выше верхней")
    row = saby_actions.get_settings(db, _scope(scope))
    for key, value in data.model_dump().items():
        setattr(row, key, value.strip() if isinstance(value, str) else value)
    db.commit()
    return {"ok": True}


# --- Автообновление из кабинета: общее для Лавки и Самоката, в админ-панели ---

class SyncIn(BaseModel):
    enabled: bool = True
    interval_minutes: int = Field(30, ge=10, le=240)
    start_time: str = Field("07:00", pattern=r"^\d{2}:\d{2}$")
    end_time: str = Field("21:00", pattern=r"^\d{2}:\d{2}$")
    weekdays: List[int] = [0, 1, 2, 3, 4, 5, 6]


def _sync_out(row) -> Dict:
    return {"enabled": bool(row.sync_enabled), "interval_minutes": row.sync_interval_minutes or 30,
            "start_time": row.sync_start_time or "07:00", "end_time": row.sync_end_time or "21:00",
            "weekdays": [int(x) for x in (row.sync_weekdays or "0,1,2,3,4,5,6").split(",") if x != ""],
            "summary": saby_actions.sync_summary(row),
            "last_at": row.sync_last_at.isoformat(timespec="minutes") if row.sync_last_at else None,
            "last_result": row.sync_last_result}


@router.get("/sync-settings")
def saby_sync_get(db: Session = Depends(get_db), admin=Depends(auth.admin_only)):
    return _sync_out(saby_actions.get_settings(db))


@router.put("/sync-settings")
def saby_sync_put(data: SyncIn, db: Session = Depends(get_db), admin=Depends(auth.admin_only)):
    days = sorted({d for d in data.weekdays if 0 <= d <= 6})
    if data.enabled and not days:
        raise HTTPException(status_code=400, detail="Выберите хотя бы один день")
    if data.start_time >= data.end_time:
        raise HTTPException(status_code=400, detail="Время «с» должно быть раньше времени «до»")
    row = saby_actions.get_settings(db)
    row.sync_enabled, row.sync_interval_minutes = data.enabled, data.interval_minutes
    row.sync_start_time, row.sync_end_time = data.start_time, data.end_time
    row.sync_weekdays = ",".join(str(d) for d in days) or "0,1,2,3,4,5,6"
    db.commit()
    return _sync_out(row)


# --- Потоки СБИС ---

class ThreadsIn(BaseModel):
    read_parallel: int = Field(5, ge=1, le=saby_client.SABY_PARALLEL)
    write_parallel: int = 1


def _threads_out(row) -> Dict:
    return {"read_parallel": saby_client.read_parallel(), "write_parallel": row.write_parallel or 1,
            "write_effective": saby_client.write_parallel(), "max": saby_client.SABY_PARALLEL,
            "write_choices": list(saby_client.WRITE_CHOICES)}


@router.get("/threads")
def saby_threads_get(db: Session = Depends(get_db), admin=Depends(auth.admin_only)):
    return _threads_out(saby_actions.get_settings(db))


@router.put("/threads")
def saby_threads_put(data: ThreadsIn, db: Session = Depends(get_db), admin=Depends(auth.admin_only)):
    if data.write_parallel not in saby_client.WRITE_CHOICES:
        raise HTTPException(status_code=400, detail="Точек при записи: 1, 2, 3 или 5")
    row = saby_actions.get_settings(db)
    row.read_parallel, row.write_parallel = data.read_parallel, data.write_parallel
    db.commit()
    # Действует сразу, и на уже идущую операцию — со следующего запроса
    saby_client.set_limits(data.read_parallel, data.write_parallel)
    return _threads_out(row)


# --- Действия ---

LABELS = {
    "create_shipments": "Создание реализаций",
    "process_shipments": "Проведение реализаций",
    "create_transport": "Создание заказа на перевозку",
    "create_waybills": "Создание ЭТрН",
}


class ActionIn(BaseModel):
    day: date
    action: str
    orders: List[str] = []            # пусто — все точки дня
    carrier_id: Optional[int] = None


KINDS = {"create_shipments": "shipment", "process_shipments": "shipment", "create_waybills": "waybill"}


@router.post("/action")
def saby_action(data: ActionIn, db: Session = Depends(get_db), admin=Depends(auth.admin_only)):
    """Действие в кабинете — фоном, с ходом выполнения в /status. Только админ, только по кнопке."""
    if data.action not in LABELS:
        raise HTTPException(status_code=400, detail="Неизвестное действие")
    if not saby_client.configured():
        raise HTTPException(status_code=400, detail="Не заданы SABY_LOGIN и SABY_PASSWORD в .env сервера")
    who = admin.login
    if data.action == "create_transport":
        if not data.carrier_id:
            raise HTTPException(status_code=400, detail="Выберите перевозчика")
        task = lambda: saby_actions.create_transport(data.day, data.orders, data.carrier_id, who)
    elif data.action == "create_shipments":
        task = lambda: saby_actions.create_shipments(data.day, data.orders, who)
    elif data.action == "process_shipments":
        task = lambda: saby_actions.process_shipments(data.day, data.orders, who)
    else:
        task = lambda: saby_actions.create_waybills(data.day, data.orders, who)
    orders = data.orders or [o.order_no for o in db.query(database.LavkaOrder)
                             .filter(database.LavkaOrder.delivery_date == data.day)]
    if not saby_sync.start(data.day, LABELS[data.action], task, kind=KINDS.get(data.action, ""), orders=orders):
        raise HTTPException(status_code=409, detail="Другая операция с СБИС ещё идёт, дождитесь её окончания")
    return {"started": True}


class SignPrepareIn(BaseModel):
    day: date
    kind: str                          # transport | waybill | upd
    orders: List[str] = []
    thumbprint: str = Field(..., min_length=20, max_length=80)


class Signature(BaseModel):
    id: str
    signature: str


class SignSendIn(BaseModel):
    token: str
    signatures: List[Signature]


@router.post("/sign/prepare")
def saby_sign_prepare(data: SignPrepareIn, admin=Depends(auth.admin_only)):
    if saby_sync.busy():
        raise HTTPException(status_code=409, detail="Идёт другая операция с СБИС, дождитесь её окончания")
    try:
        # ПодготовитьДействие — запись: под общим замком, одна запись в кабинет за раз
        with saby_client.writing("Подготовка подписи"):
            return saby_actions.prepare_signing(data.day, data.kind, data.orders, data.thumbprint)
    except saby_client.SabyBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except saby_client.SabyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/sign/send")
def saby_sign_send(data: SignSendIn, admin=Depends(auth.admin_only)):
    try:
        # Подготовка уже сделана — фоновое чтение не мешает, а другая запись подождёт:
        # при «занято» подготовка не теряется, можно нажать ещё раз
        with saby_client.writing("Отправка подписанного"):
            result = saby_actions.send_signing(data.token, {s.id: s.signature for s in data.signatures})
    except saby_client.SabyBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except saby_client.SabyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # Перечитываем день фоном: после отправки состояния меняются
    if result.get("kind", "").startswith("sm_"):
        from src import samokat_saby
        samokat_saby.start(result["day"], admin.login, "refresh")
    else:
        saby_sync.start(result["day"], "Чтение СБИС")
    return {"sent": result["sent"], "errors": result["errors"]}


@router.post("/check-transport")
def saby_check_transport(day: date, db: Session = Depends(get_db), user=Depends(auth.get_current_user)):
    """Кнопка «Проверить»: подписал ли перевозчик заказ на перевозку этого дня."""
    doc = saby_actions.our_transport(db, day)
    if doc is None:
        raise HTTPException(status_code=404, detail="На этот день нашего заказа на перевозку нет")
    try:
        state = saby_actions.check_transport(doc.saby_id)
    except saby_client.SabyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"state": state, "signed": state in saby_client.FINISHED}
