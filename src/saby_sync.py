"""Что по нашему дню поставки уже есть в СБИС. Только чтение.

Кабинет общий с Ателье (одно ИП, одна Лавка, общие адреса и нумерация), поэтому
свои документы отбираются только по связи с нашими заказами ЯЛ:

* заказ Лавки (ЗаказВх) — по номеру ЯЛ, в списке за 14 дней до поставки;
* реализация — по ссылке из карточки нашего заказа (ДокументСледствие). Саму
  реализацию не открываем, номер и состояние берём из списка за день;
* ЭТрН — по номеру ЯЛ в поле ORDERS титула; без номера — по грузу «Готовые обеды»;
* заказ на перевозку — по грузу в заявке, у Ателье «Кондитерские изделия».
  Его ЭТрН перечислены в карточке, поэтому накладные чужого заказа не открываем.

Документ, по которому работа закончена, второй раз не открывается: он в кэше.
"""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Callable, Dict, Optional, Set

from src import database, saby_client as sc, sheet_sync

logger = logging.getLogger("SabySync")

# Груз Обеда в заявке и ЭТрН. На этапе 6 переедет в настройки перевозки
OBED_CARGO = "готовые обеды"
ORDER_LOOKBACK_DAYS = 14   # заказ в СБИС датирован днём, когда Лавка его прислала

_lock = threading.Lock()
_progress: Dict = {"running": False, "day": None, "label": "", "step": "", "done": 0, "total": 0,
                   "error": None, "result": None, "finished_at": None, "kind": "", "rows": {}}


def progress() -> Dict:
    out = dict(_progress)
    out["rows"] = dict(_progress.get("rows") or {})
    return out


# --- Ход по точкам: страница рисует его в ячейке своей строки ---
# kind — колонка, над которой идёт работа (shipment, waybill, order), rows — номер
# заказа → {"s": wait | work | ok | skip | error, "t": пояснение}

def track(prog: Dict, kind: str, orders) -> None:
    prog["kind"] = kind
    prog["rows"] = {o: {"s": "wait", "t": ""} for o in orders if o}


_rows_lock = threading.Lock()


def row(prog: Dict, order_no: str, state: str, text: str = "") -> None:
    if order_no and prog.get("kind"):
        with _rows_lock:     # точки пишут из нескольких потоков — без замка одна затёрла бы другую
            rows = dict(prog.get("rows") or {})
            rows[order_no] = {"s": state, "t": text[:200]}
            prog["rows"] = rows      # целиком: читатель в другом потоке не увидит словарь на полпути


class Stale(sc.SabyError):
    """Пока фон читал, в кабинет записали — прочитанное устарело и не сохраняется."""


def commit(db, serial: Optional[int]) -> None:
    """Сохранить прочитанное. serial — номер записи на начало фонового чтения: если с тех
    пор кто-то писал в кабинет (подпись идёт мимо общей очереди), откатываем."""
    if serial is not None and sc.write_serial() != serial:
        db.rollback()
        raise Stale("в кабинет писали, пока шло чтение — обновлю в следующий раз")
    db.commit()


def _step(text: str, done: Optional[int] = None, total: Optional[int] = None) -> None:
    _progress["step"] = text
    if done is not None:
        _progress["done"] = done
    if total is not None:
        _progress["total"] = total


def _date(value: str) -> Optional[date]:
    try:
        return datetime.strptime(str(value or ""), "%d.%m.%Y").date()
    except ValueError:
        return None


def _money(value) -> Optional[Decimal]:
    try:
        return Decimal(str(value).replace(",", ".")) if str(value or "").strip() else None
    except InvalidOperation:
        return None


def _finished(doc: Optional[database.SabyDoc]) -> bool:
    return bool(doc and doc.state in sc.FINISHED)


class _Store:
    """Кэш saby_docs одного обновления: всё нужное читается одним запросом."""

    def __init__(self, db, day: date):
        self.db = db
        self.day = day
        self.rows = {d.saby_id: d for d in db.query(database.SabyDoc).filter(database.SabyDoc.delivery_date == day)}

    def get(self, saby_id: str) -> Optional[database.SabyDoc]:
        return self.rows.get(saby_id)

    def put(self, saby_id: str, kind: str, item: Optional[dict] = None, **fields) -> database.SabyDoc:
        row = self.rows.get(saby_id) or self.db.query(database.SabyDoc).filter_by(saby_id=saby_id).first()
        if row is None:
            row = database.SabyDoc(saby_id=saby_id, kind=kind, delivery_date=self.day)
            self.db.add(row)
        self.rows[saby_id] = row
        row.kind, row.delivery_date = kind, self.day
        if item is not None:
            row.number = str(item.get("Номер") or "").strip() or row.number
            row.doc_date = _date(item.get("Дата")) or row.doc_date
            row.state = sc.state(item) or row.state
            row.attachments = ",".join(sc.attachments(item))[:300]
            row.link = item.get("СсылкаДляНашаОрганизация") or row.link
            if item.get("Удален") == "Да":
                row.state = "Удалён"
            amount = _money(item.get("Сумма"))
            if amount is not None:
                row.amount = amount
            if item.get("Примечание") and kind in ("order", "shipment"):
                row.address = str(item["Примечание"])[:400]
        for key, value in fields.items():
            setattr(row, key, value)
        row.checked_at = datetime.utcnow()
        return row


def _orders(sid: str, store: _Store, ours: Set[str]) -> Dict[str, dict]:
    """Наши заказы Лавки в СБИС и ссылки из них на реализации."""
    _step("Ищу заказы Лавки")
    found: Dict[str, dict] = {}
    start = store.day - timedelta(days=ORDER_LOOKBACK_DAYS)
    for item in sc.list_documents(sid, sc.DOCS_URL, sc.ORDER_TYPE, start=start, end=store.day):
        number = str(item.get("Номер") or "").strip()
        if number in ours:
            found[number] = item
    # Кого не нашли по датам — ищем маской: заказ мог прийти раньше окна
    for number in sorted(ours - set(found)):
        for item in sc.list_documents(sid, sc.DOCS_URL, sc.ORDER_TYPE, mask=number, pages=1):
            if str(item.get("Номер") or "").strip() == number:
                found[number] = item
                break

    links: Dict[str, dict] = {}
    todo = []
    for number, item in sorted(found.items()):
        cached = store.get(item["Идентификатор"])
        known = [d for d in store.rows.values() if d.kind == "shipment" and d.parent_id == item["Идентификатор"]]
        if _finished(cached) and known:
            links[number] = {"id": known[0].saby_id, "number": known[0].number, "date": ""}
            store.put(item["Идентификатор"], "order", item, order_no=number)
        else:
            todo.append((number, item))
    # Карточки — в несколько потоков, а в базу пишет только этот поток
    cards = sc.pmap(lambda pair: sc.read_card(sid, sc.DOCS_URL, pair[1]["Идентификатор"], sc.ORDER_TYPE), todo,
                    lambda i, n: _step(f"Читаю заказы Лавки: {i} из {n}", i, n))
    for (number, item), card in zip(todo, cards):
        if isinstance(card, Exception):
            raise card
        store.put(item["Идентификатор"], "order", item, order_no=number, read_at=datetime.utcnow())
        shipments = sc.consequences(card, sc.SHIPMENT_TYPE)
        if shipments:
            links[number] = shipments[-1]
    return links


def _shipments(sid: str, store: _Store, links: Dict[str, dict]) -> None:
    """Реализации по ссылкам из заказов — только из списка, без открытия."""
    _step("Смотрю реализации в списке за день")
    by_id = {}
    for item in sc.list_documents(sid, sc.DOCS_URL, sc.SHIPMENT_TYPE, start=store.day, end=store.day):
        by_id[item["Идентификатор"]] = item
    for order_no, link in links.items():
        item = by_id.get(link["id"])
        if item is None and link.get("number"):
            # Реализация датирована не днём поставки — ищем маской по номеру, тоже списком
            for candidate in sc.list_documents(sid, sc.DOCS_URL, sc.SHIPMENT_TYPE, mask=link["number"], pages=1):
                if candidate["Идентификатор"] == link["id"]:
                    item = candidate
                    break
        parent = next((d.saby_id for d in store.rows.values() if d.kind == "order" and d.order_no == order_no), None)
        store.put(link["id"], "shipment", item, order_no=order_no, parent_id=parent,
                  number=(item or {}).get("Номер") or link.get("number"))


def _gone(store: _Store, kind: str, seen: Set[str], background: bool) -> None:
    """Документы дня, которых в списке кабинета больше нет, — удалены там руками.
    В фоне пустой список ничего не помечает: пустой ответ похож на сбой."""
    if background and not seen:
        return
    for doc in store.rows.values():
        if doc.kind == kind and doc.saby_id not in seen:
            doc.state = "Удалён"


def _transport(sid: str, store: _Store, ours: Set[str], background: bool = False) -> None:
    """Заказы на перевозку дня и их ЭТрН. Свои — по грузу, накладные — по ORDERS."""
    _step("Смотрю заказы на перевозку")
    # Заказ на перевозку и ЭТрН Самоката у нас записаны (sm_…): груз у них тот же,
    # «Готовые обеды», поэтому отличаем по записи, а не по грузу, и не трогаем их
    samokat = {d.saby_id for d in store.rows.values() if d.kind.startswith("sm_")}
    transports = [t for t in sc.list_documents(sid, sc.TMS_URL, sc.TRANSPORT_TYPE, start=store.day, end=store.day)
                  if t["Идентификатор"] not in samokat]
    foreign_waybills: Set[str] = set()
    our_waybills: Dict[str, str] = {}
    # Карточки заказов на перевозку читаем каждый раз: только из них видно, какие ЭТрН
    # чужие и открывать их не нужно. Груз заявки не меняется — файл заявки скачиваем,
    # только пока груз не известен. Всё это — в несколько потоков, в базу пишет этот
    # Из базы — здесь, а не в потоках: сессия SQLAlchemy не для нескольких потоков
    known_cargo = {i["Идентификатор"]: (store.get(i["Идентификатор"]).cargo or "")
                   for i in transports if store.get(i["Идентификатор"]) is not None}

    def read(item):
        card = sc.read_card(sid, sc.TMS_URL, item["Идентификатор"], sc.TRANSPORT_TYPE)
        if known_cargo.get(item["Идентификатор"]):
            return card, known_cargo[item["Идентификатор"]]
        xml = sc.attachment_xml(sid, card, "ЗаказЗаявка")
        found = sc.CARGO_RE.search(xml)
        return card, (found.group(1) if found else "")

    _gone(store, "transport", {t["Идентификатор"] for t in transports}, background)
    cards = sc.pmap(read, transports)
    for item, got in zip(transports, cards):
        if isinstance(got, Exception):
            raise got
        card, cargo = got
        mine = cargo.strip().lower() == OBED_CARGO
        store.put(item["Идентификатор"], "transport", item, cargo=cargo[:150] or None, ours=mine,
                  party=sc.party_name(card)[:300] or None, read_at=datetime.utcnow())
        for child in sc.consequences(card, sc.WAYBILL_TYPE):
            if mine:
                our_waybills[child["id"]] = item["Идентификатор"]
            else:
                foreign_waybills.add(child["id"])

    waybills = list(sc.list_documents(sid, sc.TMS_URL, sc.WAYBILL_TYPE, start=store.day, end=store.day))
    todo = [w for w in waybills if w["Идентификатор"] not in foreign_waybills and w["Идентификатор"] not in samokat]
    _gone(store, "waybill", {w["Идентификатор"] for w in waybills}, background)
    unread = []
    for item in todo:
        cached = store.get(item["Идентификатор"])
        parent = our_waybills.get(item["Идентификатор"])
        if cached and cached.read_at and (cached.order_no or cached.cargo):
            store.put(item["Идентификатор"], "waybill", item, parent_id=parent or cached.parent_id,
                      ours=(cached.order_no or "") in ours)
        else:
            unread.append(item)

    def read(item):
        card = sc.read_card(sid, sc.TMS_URL, item["Идентификатор"], sc.WAYBILL_TYPE)
        return sc.waybill_facts(sc.attachment_xml(sid, card, "ЭТрН"))

    facts_list = sc.pmap(read, unread, lambda i, n: _step(f"Читаю ЭТрН: {i} из {n}", i, n))
    for item, facts in zip(unread, facts_list):
        if isinstance(facts, Exception):
            raise facts
        # Своя — только по номеру ЯЛ: груз «Готовые обеды» есть и у накладных Самоката
        mine = facts["order_no"] in ours
        store.put(item["Идентификатор"], "waybill", item, order_no=facts["order_no"] or None,
                  cargo=facts["cargo"][:150] or None, address=facts["address"][:400] or None,
                  parent_id=our_waybills.get(item["Идентификатор"]), ours=mine, read_at=datetime.utcnow())


def refresh_day(day: date, serial: Optional[int] = None) -> None:
    """serial — у фонового чтения: номер записи на его начало (см. commit)."""
    db = database.SessionLocal()
    try:
        ours = {o.order_no for o in db.query(database.LavkaOrder).filter(database.LavkaOrder.delivery_date == day)}
        if not ours:
            raise sc.SabyError("На этот день наших заказов нет")
        store = _Store(db, day)
        _step("Вход в СБИС")
        sid = sc.login()
        links = _orders(sid, store, ours)
        commit(db, serial)
        _shipments(sid, store, links)
        commit(db, serial)
        _transport(sid, store, ours, background=serial is not None)
        commit(db, serial)
    finally:
        db.close()


def _worker(day: date, label: str, action: Optional[Callable[[], Dict]]) -> None:
    """Одна операция с кабинетом: действие (если есть), затем перечитать день.

    Перечитываем всегда, даже после ошибки: часть документов могла успеть
    создаться, и страница должна показать кабинет как есть, а не как задумано.
    """
    try:
        with _lock:
            try:
                if action is not None:
                    # Перед записью — свежий кабинет: точку могли провести руками минуту назад
                    _step("Сверяю день с кабинетом")
                    refresh_day(day)
                    with sc.writing(label):
                        _progress["result"] = action() or {}
            finally:
                _step("Перечитываю день")
                refresh_day(day)
        _progress["error"] = None
    except sc.SabyError as exc:
        _progress["error"] = str(exc)
    except Exception as exc:
        logger.error(f"Ошибка операции СБИС «{label}» за {day}: {exc}", exc_info=True)
        _progress["error"] = f"Сбой: {exc}"
    finally:
        _progress["running"] = False
        _progress["finished_at"] = sheet_sync.local_now().isoformat(timespec="seconds")


def busy() -> bool:
    """Идёт ли какая-нибудь операция с кабинетом: своя или Самоката."""
    from src import samokat_saby     # здесь: samokat_saby сам импортирует этот модуль
    return bool(_progress["running"] or samokat_saby.progress()["running"] or sc.writing_now())


def start(day: date, label: str = "Чтение СБИС", action: Optional[Callable[[], Dict]] = None,
          kind: str = "", orders=()) -> bool:
    """Запустить операцию в фоне. Занято — False: одна операция с кабинетом за раз.

    kind и orders — над какой колонкой и какими точками идёт работа: страница
    покажет ход в строках таблицы."""
    if busy():
        return False
    _progress.update(running=True, day=day.isoformat(), label=label, step="Начинаю", done=0, total=0,
                     error=None, result=None, kind="", rows={})
    if kind:
        track(_progress, kind, orders)
    threading.Thread(target=_worker, args=(day, label, action), name="saby-task", daemon=True).start()
    return True


def step(text: str, done: Optional[int] = None, total: Optional[int] = None) -> None:
    _step(text, done, total)


# --- Автообновление по расписанию ---

AUTO_BACK_DAYS = 2    # вчерашние и позавчерашние поставки: Лавка принимает товар, приходят акты
AUTO_AHEAD_DAYS = 3   # ближайшие поставки: по ним сейчас и идёт работа с документами


def auto_days(db) -> list:
    """Дни поставки с нашими заказами вокруг сегодняшнего — их и обновляем: (день, Лавка?, Самокат?)."""
    today = sheet_sync.local_now().date()
    window = (today - timedelta(days=AUTO_BACK_DAYS), today + timedelta(days=AUTO_AHEAD_DAYS))
    lavka = {d for (d,) in db.query(database.LavkaOrder.delivery_date)
             .filter(database.LavkaOrder.delivery_date.between(*window)).distinct()}
    samokat = {d for (d,) in db.query(database.SamokatOrder.delivery_date)
               .filter(database.SamokatOrder.delivery_date.between(*window)).distinct()}
    return [(d, d in lavka, d in samokat) for d in sorted(lavka | samokat)]


def _auto_worker(days: list) -> None:
    done, failed = [], {}
    try:
        with _lock:
            from src import samokat_saby
            for i, (day, lavka, samokat) in enumerate(days, start=1):
                _progress["day"] = day.isoformat()
                _step(f"Обновляю {day.strftime('%d.%m')} ({i} из {len(days)})", i, len(days))
                try:
                    if sc.writing_now():
                        raise Stale("идёт запись в СБИС — обновлю в следующий раз")
                    serial = sc.write_serial()
                    if lavka:
                        refresh_day(day, serial)
                    if samokat:
                        # В фоне пустой список кабинета ничего у нас не удаляет: слишком похоже на сбой
                        samokat_saby.refresh_day(day, step=lambda text, *_: _step(
                            f"Самокат {day.strftime('%d.%m')}: {text}", i, len(days)), serial=serial)
                    done.append(day.strftime("%d.%m"))
                except sc.SabyError as exc:
                    failed[day.strftime("%d.%m")] = str(exc)
                except Exception as exc:
                    logger.error(f"Автообновление СБИС за {day}: {exc}", exc_info=True)
                    failed[day.strftime("%d.%m")] = f"сбой: {exc}"
        _progress["error"] = "; ".join(f"{k}: {v}" for k, v in failed.items()) or None
    finally:
        text = f"обновлено: {', '.join(done) or 'ничего'}" + (f"; ошибки: {len(failed)}" if failed else "")
        db = database.SessionLocal()
        try:
            row = db.query(database.SabySettings).first()
            if row is not None:
                row.sync_last_result = text[:300]
                db.commit()
        finally:
            db.close()
        _progress["running"] = False
        _progress["finished_at"] = sheet_sync.local_now().isoformat(timespec="seconds")


def start_auto(days: list) -> bool:
    if not days or busy():
        return False
    _progress.update(running=True, day=days[0][0].isoformat(), label="Автообновление", step="Начинаю",
                     done=0, total=len(days), error=None, result=None, kind="", rows={})
    threading.Thread(target=_auto_worker, args=(days,), name="saby-auto", daemon=True).start()
    return True
