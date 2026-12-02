"""Действия в кабинете СБИС по дню поставки: реализации, заказ на перевозку, ЭТрН, подпись.

Перенесено из ka-webapp (edo, saby, routers/yandex) и подогнано под Обед.
Всё запускает только админ, по кнопке, по выбранным точкам. Правила оттуда же:

* реализацию не открываем, пока она не завершена (saby_client.read_card);
* в чужой документ не пишем: проводим только реализацию, где номер и адрес те,
  что ждём, — свою мы так и создаём;
* перед записью состояние перечитываем: отправленное не отзывается;
* ошибка по одной точке не останавливает остальные, но честно показывается.
"""
from __future__ import annotations

import base64
import logging
import re
import secrets
import threading
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from src import database, desadv, saby_client as sc, saby_sync, sheet_sync, upd_registry
from src.service import parse_weight

logger = logging.getLogger("SabyActions")

PROGRAM_VERSION = "Obed Store HUB 1.0"
TRANSPORT_RULE, TRANSPORT_ATTACH, TRANSPORT_KND = "Заказ на перевозку", "ЗаказЗаявка", "1110361"
WAYBILL_RULE, WAYBILL_ATTACH, WAYBILL_KND = "Транспортная накладная", "ЭТрН", "1110339"
FORMAT_VERSION = "5.01"
TARE_CODE = "FT"          # термоупаковка
MASS_METHOD = "01"        # взвешивание, как в накладных из кабинета
ORDER_ACTIONS = ("Отправить", "Отправить черновик")
WAYBILL_ACTIONS = ("Погружен",)   # титул грузоотправителя подписывают отметкой о погрузке
DRAFT = "Документ редактируется"
NOTICE_BUDGET = 20        # сколько завершённых реализаций открыть ради каталога позиций


class ActionError(sc.SabyError):
    pass


# --- Настройки и стороны ---

SETTINGS_IDS = {"lavka": 1, "samokat": 2}
# Поля, которые у Самоката свои: перевозка и ЭТрН. Остальное (автообновление,
# проверка подписи перевозчика) — общее, в строке Лавки
OWN_FIELDS = ("hide_split_shipments", "hide_split_transport", "hide_split_waybills", "hide_check", "pickup_address", "pickup_time",
              "departure_time", "unload_time", "cargo_name", "cargo_state", "bag_weight_kg", "place_volume_m3",
              "bag_length_cm", "bag_width_cm", "bag_height_cm", "temp_min", "temp_max", "sanitary_norms",
              "vehicle_type", "body_type", "loading_type", "capacity_t", "volume_m3", "last_carrier_id")


def get_settings(db, scope: str = "lavka") -> database.SabySettings:
    """Настройки СБИС страницы: lavka (строка 1) или samokat (строка 2).
    Настройки Самоката при первом обращении копируются с Лавки — дальше живут сами."""
    row_id = SETTINGS_IDS[scope]
    row = db.get(database.SabySettings, row_id)
    if row is None:
        row = database.SabySettings(id=row_id)
        if row_id != 1:
            base = get_settings(db)
            for field in OWN_FIELDS:
                setattr(row, field, getattr(base, field))
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def _parties(db) -> Tuple[database.LegalEntity, database.LegalEntity]:
    own = (db.query(database.LegalEntity).filter_by(role="own", is_active=True)
           .order_by(database.LegalEntity.is_default.desc()).first())
    buyer = (db.query(database.LegalEntity).filter_by(role="buyer", is_active=True)
             .order_by(database.LegalEntity.is_default.desc()).first())
    if own is None:
        raise ActionError("Не заполнено своё юрлицо (раздел «Юрлица»)")
    if buyer is None:
        raise ActionError("Не заполнен покупатель — ООО «Яндекс.Лавка» (раздел «Юрлица»)")
    if not own.phone:
        raise ActionError("У своего юрлица нет телефона — без него ЭТрН не проходит проверку формата")
    return own, buyer


def _fio(entity) -> Dict[str, str]:
    return {k: v for k, v in (("Фамилия", entity.last_name), ("Имя", entity.first_name),
                              ("Отчество", entity.middle_name)) if v}


def _composer(own) -> str:
    return " ".join(p for p in ("Индивидуальный предприниматель", *_fio(own).values()) if p)


def _num(value) -> str:
    text = f"{Decimal(str(value)):f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


# --- Вес груза ---
#
# Вес точки — позиции заказа (штуки × вес штуки) плюс тара. Вес штуки: ручная
# правка в карточке товара, иначе из названия Лавки («…, 250 г»), иначе из
# названия в справочнике. Что не определилось, считаем нулём и показываем.

LAVKA_WEIGHT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(кг|г)(?![а-яё])", re.IGNORECASE)


def item_grams(name: str, product: Optional[database.Product]) -> Optional[int]:
    if product is not None and product.weight_grams:
        return int(product.weight_grams)
    found = LAVKA_WEIGHT_RE.findall(name or "")
    if found:
        # Последнее число: в начале названия бывают числа состава, вес — в конце
        value, unit = found[-1]
        return int(Decimal(value.replace(",", ".")) * (1000 if unit.lower() == "кг" else 1))
    if product is not None and product.name_from_sheet:
        return parse_weight(product.name_from_sheet)
    return None


def cargo_weights(db, orders: List[database.LavkaOrder], bag_kg: float) -> Tuple[Dict[str, Decimal], List[str]]:
    """Вес каждой точки в кг (с тарой) и названия позиций, чей вес неизвестен."""
    codes = {line.barcode for o in orders for line in o.lines}
    products = {p.barcode: p for p in db.query(database.Product).filter(database.Product.barcode.in_(codes))} if codes else {}
    weights, unknown = {}, set()
    for o in orders:
        grams = 0
        for line in o.lines:
            one = item_grams(line.name, products.get(line.barcode))
            if one is None:
                unknown.add(line.name)
                continue
            grams += one * int(line.quantity or 0)
        weights[o.order_no] = (Decimal(grams) / 1000 + Decimal(str(bag_kg or 0))).quantize(Decimal("0.001"))
    return weights, sorted(unknown)


# --- Точки дня ---

def _orders(db, day: date, numbers: List[str]) -> List[database.LavkaOrder]:
    from sqlalchemy.orm import joinedload
    query = (db.query(database.LavkaOrder).options(joinedload(database.LavkaOrder.point),
                                                   joinedload(database.LavkaOrder.lines))
             .filter(database.LavkaOrder.delivery_date == day))
    orders = query.all()
    if numbers:
        wanted = set(numbers)
        orders = [o for o in orders if o.order_no in wanted]
    if not orders:
        raise ActionError("Не выбрано ни одной точки")
    return sorted(orders, key=lambda o: o.point.name or "")


def _registry_row(db, day: date, order: database.LavkaOrder, used: set) -> Optional[database.UpdRow]:
    """Строка реестра 1С для точки: по адресу, как в ka-webapp. Сумма — только проверка."""
    for row in upd_registry.rows_for(db, day, upd_registry.LAVKA_INN):
        if row.id not in used and upd_registry.same_address(order.point.address or "", row.address or ""):
            return row
    return None


# --- Реализации ---

def _find_order(sid: str, number: str) -> Optional[dict]:
    for item in sc.list_documents(sid, sc.DOCS_URL, sc.ORDER_TYPE, mask=number, pages=1):
        if str(item.get("Номер") or "").strip() == number:
            return item
    return None


def _shipment_of(sid: str, order_card: dict) -> Optional[dict]:
    """Реализация, сделанная из заказа, — из списка, без открытия."""
    links = sc.consequences(order_card, sc.SHIPMENT_TYPE)
    if not links:
        return None
    link = links[-1]
    for item in sc.list_documents(sid, sc.DOCS_URL, sc.SHIPMENT_TYPE, mask=link["number"], pages=1):
        if item["Идентификатор"] == link["id"]:
            return item
    return {"Идентификатор": link["id"], "Номер": link["number"], "Состояние": {"Название": ""}}


def _buyer_inn(item: dict) -> str:
    return (((item.get("Контрагент") or {}).get("СвЮЛ")) or {}).get("ИНН") or ""


def _approval_stage(order_card: dict) -> str:
    return next((st.get("Идентификатор", "") for st in order_card.get("Этап") or []
                 if st.get("Название") == "Утверждение"), "")


NOTICE_TTL = 6 * 3600          # образец уведомления меняется редко — держим шесть часов
_notice_cache: Dict[str, tuple] = {}   # ИНН покупателя → (время, текст образца)


def _notices(db, sid: str, needed: set, day: date, buyer_inn: str) -> Tuple[str, Dict[str, dict]]:
    """Образец уведомления и каталог позиций — из завершённых реализаций Лавки.

    Покупателя отбираем прямо по списку (Контрагент в строке списка): свежие завершённые
    реализации — почти сплошь Самоката, без уведомления, и раньше их открывали подряд —
    до 20 с на создание. Открываем только завершённые Лавки, пачками в несколько потоков,
    а разбираем строго в порядке списка — образец тот же, что был. Не больше
    NOTICE_BUDGET после образца. Найденное кладём в edo_items, чтобы не искать снова.
    """
    known = {i.buyer_code: {"name": i.name, "code": i.code} for i in db.query(database.EdoItem)}
    cached = _notice_cache.get(buyer_inn)
    template = cached[1] if cached and time.time() - cached[0] < NOTICE_TTL else ""
    found: Dict[str, dict] = {}
    if template and needed <= set(known):
        return template, known
    batch_size = max(1, sc.read_parallel())
    candidates = (item for item in sc.list_documents(sid, sc.DOCS_URL, sc.SHIPMENT_TYPE, start=day - timedelta(days=90),
                                                     end=day, pages=12)
                  if sc.state(item) in sc.FINISHED and (not buyer_inn or _buyer_inn(item) in (buyer_inn, "")))

    def read(item):
        card = sc.read_card(sid, sc.DOCS_URL, item["Идентификатор"], sc.SHIPMENT_TYPE, state=sc.state(item))
        return sc.xml_attachment(sid, card, "УведомлОтгр")

    opened = 0
    done = False
    while not done:
        batch = [item for _, item in zip(range(batch_size), candidates)]
        if not batch:
            break
        opened += len(batch)
        saby_sync.step(f"Читаю номенклатуру: завершённые реализации Лавки, {opened}")
        for text in sc.pmap(read, batch):
            if isinstance(text, Exception):
                raise text
            if not text:
                continue
            notice = ET.fromstring(text)
            node = notice.find("Документ/Стороны/Покупатель/СвЮЛ")
            if buyer_inn and (node.get("ИНН") if node is not None else "") != buyer_inn:
                continue
            template = template or text
            body = notice.find("Документ")
            for row in body.iter("СтрТабл") if body is not None else []:
                code = row.get("КодПокупателя") or ""
                if code and code not in known and code not in found:
                    found[code] = {"name": row.get("Название"), "code": row.get("КодПоставщика")}
            if template and needed <= set(known) | set(found):
                done = True
                break
        if template and opened >= NOTICE_BUDGET:
            break
    if not template:
        raise ActionError("Среди реализаций за три месяца нет завершённой по Лавке — не с чего взять образец документа")
    if not (cached and cached[1] == template):
        _notice_cache[buyer_inn] = (time.time(), template)
    for code, value in found.items():
        db.add(database.EdoItem(buyer_code=code, name=(value["name"] or "")[:300], code=(value["code"] or "")[:60]))
    db.commit()
    return template, {**known, **found}


def _row(order_no: str, state: str, text: str = "") -> None:
    """Ход по точке — для ячейки в таблице страницы «СБИС»."""
    saby_sync.row(saby_sync._progress, order_no, state, text)


def create_shipments(day: date, numbers: List[str], user: str) -> Dict:
    """Реализации черновиком, сразу заполненные: номер УПД из реестра, адрес, позиции."""
    db = database.SessionLocal()
    result = {"done": [], "errors": {}, "notes": [], "skipped": []}
    try:
        orders = _orders(db, day, numbers)
        saby_sync.step("Вход в СБИС")
        sid = sc.login()
        used, ready, needed, todo = set(), [], set(), []
        for order in orders:
            row = _registry_row(db, day, order, used)
            if row is None:
                result["errors"][order.point.name] = "нет строки в реестре 1С — загрузите реестр"
                _row(order.order_no, "error", "нет строки в реестре 1С")
                continue
            used.add(row.id)
            todo.append((order, row))

        def fetch(pair):
            order = pair[0]
            _row(order.order_no, "work", "читаю заказ")
            item = _find_order(sid, order.order_no)
            if item is None:
                return None
            card = sc.read_card(sid, sc.DOCS_URL, item["Идентификатор"], sc.ORDER_TYPE)
            card["Идентификатор"] = item["Идентификатор"]
            if sc.consequences(card, sc.SHIPMENT_TYPE):
                return card, ""
            return card, sc.xml_attachment(sid, card, "Заказ")

        # Читаем заказы в несколько потоков, создаём — по одному
        fetched = sc.pmap(fetch, todo, lambda i, n: saby_sync.step(f"Читаю заказы: {i} из {n}", i, n))
        for (order, row), got in zip(todo, fetched):
            label = order.point.name
            if isinstance(got, Exception):
                result["errors"][label] = str(got)
                _row(order.order_no, "error", str(got))
                continue
            if got is None:
                result["errors"][label] = f"заказ {order.order_no} в СБИС не найден"
                _row(order.order_no, "error", "заказ в СБИС не найден")
                continue
            card, order_xml = got
            if sc.consequences(card, sc.SHIPMENT_TYPE):
                result["skipped"].append(label)   # реализация уже есть — делать нечего
                _row(order.order_no, "skip", "реализация уже есть")
                continue
            if not order_xml:
                result["errors"][label] = "в заказе нет вложения с позициями"
                _row(order.order_no, "error", "в заказе нет позиций")
                continue
            _row(order.order_no, "wait", "в очереди")
            ready.append((order, row, card, order_xml))
            needed |= {r.get("КодПокупателя") or "" for r in ET.fromstring(order_xml).iter("СтрТабл")} - {""}
        if not ready:
            return result
        inn = ((ready[0][2].get("Контрагент") or {}).get("СвЮЛ") or {}).get("ИНН") or ""
        template, catalogue = _notices(db, sid, needed, day, inn)
        # Всё, что нужно потокам, — простыми значениями: _notices сохранял в базу, объекты
        # сессии устарели, а перечитывать их из нескольких потоков нельзя
        jobs = [{"label": order.point.name, "order_no": order.order_no, "number": row.number,
                 "note": row.address or order.point.name, "card": card, "xml": order_xml}
                for order, row, card, order_xml in ready]
        total = len(jobs)
        counter = _Counter()

        def create(job):
            _row(job["order_no"], "work", "создаю")
            name, content = desadv.build(job["xml"], template, number=job["number"], day=day, note=job["note"],
                                         catalogue=catalogue)
            card = job["card"]
            try:
                sc.write_document(sid, sc.DOCS_URL, {
                    "Тип": sc.SHIPMENT_TYPE, "Номер": job["number"], "Дата": day.strftime("%d.%m.%Y"),
                    "Примечание": job["note"],
                    "НашаОрганизация": card.get("НашаОрганизация") or {},
                    "Контрагент": card.get("Контрагент") or {},
                    "ДополнительныеПоля": {"НомерТоварнойНакладной": job["number"],
                                           "ДатаТоварнойНакладной": day.strftime("%d.%m.%y")},
                    "ДокументОснование": [{"ВидСвязи": "Обычная связь",
                                           "Документ": {"Идентификатор": card["Идентификатор"]}}],
                    "Вложение": [{"Файл": {"Имя": f"{name}.xml",
                                           "ДвоичныеДанные": base64.b64encode(content).decode()}}],
                })
            except sc.SabyError as exc:
                # Обрыв связи: запись могла пройти. Не повторяем — смотрим, есть ли реализация у заказа
                if not sc.is_link_error(exc):
                    raise
                again = sc.read_card(sid, sc.DOCS_URL, card["Идентификатор"], sc.ORDER_TYPE)
                if not sc.consequences(again, sc.SHIPMENT_TYPE):
                    raise ActionError(f"{exc}. Реализации у заказа нет — можно повторить «Создать»") from exc
            finally:
                saby_sync.step(f"Создаю реализации: {counter.next()} из {total}", counter.value, total)
            return desadv.unknown_positions(job["xml"], catalogue)

        saby_sync.step(f"Создаю реализации: 0 из {total}", 0, total)
        for job, got in zip(jobs, sc.pmap_writes(create, jobs, on_brake=_brake(result))):
            if isinstance(got, Exception):
                result["errors"][job["label"]] = str(got)
                _row(job["order_no"], "error", str(got))
                continue
            result["done"].append(job["label"])
            _row(job["order_no"], "ok", "создана")
            if got:
                result["notes"].append(f"{job['label']}: названия из заказа Лавки, нет в каталоге — {', '.join(got)}")
        return result
    finally:
        db.close()


class _Counter:
    """Счётчик готовых точек для строки хода — из нескольких потоков."""

    def __init__(self):
        self.value = 0
        self._lock = threading.Lock()

    def next(self) -> int:
        with self._lock:
            self.value += 1
            return self.value


def _brake(result: Dict):
    def on_brake(exc):
        result["notes"].append(f"СБИС ограничил запросы ({exc}) — дальше по одной точке")
    return on_brake


# --- Проведение ---
#
# Проведённой точка считается, только когда утверждён заказ Лавки. Если реализация
# ушла, а заказ не утверждён (связь оборвалась между «Отправить» и «Утвердить»),
# точка ждёт утверждения: «Провести» только утвердит заказ, реализацию повторно не шлёт.
# Пустое или незнакомое состояние реализации — отказ, а не отправка.

SENT_STATES = ("Отправлен", "Доставлен", "Выполнение завершено", "Состояние не определено", "Ошибка", "Отклон",
               "Подписан", "Получен", "В обработке")


def _point_state(sid: str, order_no: str) -> dict:
    """Точка вживую: заказ из списка и карточки, реализация — только из списка."""
    item = _find_order(sid, order_no)
    if item is None:
        return {"item": None}
    card = sc.read_card(sid, sc.DOCS_URL, item["Идентификатор"], sc.ORDER_TYPE)
    return {"item": item, "card": card, "shipment": _shipment_of(sid, card)}


def _phase(point: dict) -> str:
    """approved — заказ утверждён; draft — реализация черновиком, надо провести;
    needs_approval — реализация ушла, заказ не утверждён; none — реализации нет;
    unknown — состояние реализации не понять."""
    if point.get("item") is None:
        return "no_order"
    if sc.state(point["card"]) in sc.FINISHED:
        return "approved"
    shipment = point.get("shipment")
    if shipment is None:
        return "none"
    state = sc.state(shipment)
    if state == DRAFT:
        return "draft"
    if state and any(state.startswith(s) for s in SENT_STATES):
        return "needs_approval"
    return "unknown"


def process_shipments(day: date, numbers: List[str], user: str) -> Dict:
    """Провести: отправить реализацию и утвердить заказ. Подпись не нужна."""
    db = database.SessionLocal()
    result = {"done": [], "errors": {}, "notes": [], "skipped": []}
    try:
        orders = _orders(db, day, numbers)
        used, jobs = set(), []
        for order in orders:
            row = _registry_row(db, day, order, used)
            if row is not None:
                used.add(row.id)
            jobs.append({"label": order.point.name, "order_no": order.order_no,
                         "number": row.number if row else None,
                         "note": (row.address or order.point.name) if row else None})
        saby_sync.step("Вход в СБИС")
        sid = sc.login()
        # Все точки читаем заранее, в несколько потоков; пишем потом
        for job in jobs:
            _row(job["order_no"], "work", "читаю")
        states = sc.pmap(lambda job: _point_state(sid, job["order_no"]), jobs,
                         lambda i, n: saby_sync.step(f"Читаю точки: {i} из {n}", i, n))
        todo = []
        for job, point in zip(jobs, states):
            label = job["label"]
            if isinstance(point, Exception):
                result["errors"][label] = str(point)
                _row(job["order_no"], "error", str(point))
                continue
            phase = _phase(point)
            if phase == "approved":
                # Проведённую не трогаем и ошибкой не считаем: при «все точки» это обычный случай
                result["skipped"].append(label)
                _row(job["order_no"], "skip", "уже проведена")
                continue
            problem = {"no_order": f"заказ {job['order_no']} в СБИС не найден",
                       "none": "реализации ещё нет — сначала «Создать»",
                       "unknown": f"состояние реализации «{sc.state(point.get('shipment') or {}) or 'пусто'}» не понятно — "
                                  "обновите из СБИС; сами не отправляем"}.get(phase)
            if problem is None:
                shipment = point["shipment"]
                number = str(shipment.get("Номер") or "").strip()
                note = str(shipment.get("Примечание") or "")
                # Чужую реализацию не правим и не отправляем: только ту, где всё как мы создаём
                if job["number"] is None or number != job["number"] or note != job["note"]:
                    problem = (f"в реализации № {number or '—'} не тот номер или адрес "
                               f"(ждём № {job['number'] or '—'}). Проверьте в кабинете — сами не правим")
            if problem:
                result["errors"][label] = problem
                _row(job["order_no"], "error", problem)
                continue
            _row(job["order_no"], "wait", "в очереди" if phase == "draft" else "ждёт утверждения заказа")
            todo.append((job, point, phase))

        total = len(todo)
        counter = _Counter()

        def process(entry):
            job, point, phase = entry
            _row(job["order_no"], "work", "провожу" if phase == "draft" else "утверждаю заказ")
            try:
                if phase == "draft":
                    sc.run_action(sid, sc.DOCS_URL, point["shipment"]["Идентификатор"], "Отправка", "Отправить")
                sc.run_action(sid, sc.DOCS_URL, point["item"]["Идентификатор"], "Утверждение", "Утвердить",
                              _approval_stage(point["card"]))
            except sc.SabyError as exc:
                if not sc.is_link_error(exc):
                    raise
                # Обрыв связи: не повторяем, а смотрим, что по факту
                after = _phase(_point_state(sid, job["order_no"]))
                if after == "approved":
                    return "проведена (ответ потерялся, проверено по кабинету)"
                if after == "needs_approval":
                    raise ActionError(f"{exc}. Реализация ушла, заказ не утверждён — нажмите «Провести» ещё раз: "
                                      "отправка не повторится, только утверждение") from exc
                raise ActionError(f"{exc}. По кабинету точка не проведена — можно повторить") from exc
            finally:
                saby_sync.step(f"Провожу точки: {counter.next()} из {total}", counter.value, total)
            return "проведена" if phase == "draft" else "заказ утверждён"

        saby_sync.step(f"Провожу точки: 0 из {total}", 0, total)
        outcome = sc.pmap_writes(process, todo, on_brake=_brake(result))
        for (job, _, _), got in zip(todo, outcome):
            if isinstance(got, Exception):
                result["errors"][job["label"]] = str(got)
                _row(job["order_no"], "error", str(got))
            else:
                result["done"].append(job["label"])
                _row(job["order_no"], "ok", got)
        _verify(sid, [job for job, _, _ in todo], result)
        return result
    finally:
        db.close()


def _verify(sid: str, jobs: List[dict], result: Dict) -> None:
    """Сверка после проведения: все тронутые точки перечитываем. Ошибка, за которой точка
    по факту проведена, переезжает в проведённые; проведённая без утверждённого заказа —
    отдельной строкой."""
    if not jobs:
        return
    saby_sync.step("Сверяю проведённое с кабинетом")
    phases = sc.pmap(lambda job: _phase(_point_state(sid, job["order_no"])), jobs)
    for job, phase in zip(jobs, phases):
        label = job["label"]
        if isinstance(phase, Exception):
            result["notes"].append(f"{label}: сверка не удалась — {phase}")
            continue
        if phase == "approved" and label in result["errors"]:
            result["errors"].pop(label)
            result["done"].append(label)
            _row(job["order_no"], "ok", "проведена (по сверке с кабинетом)")
        elif phase == "needs_approval":
            result["notes"].append(f"{label}: реализация отправлена, а заказ не утверждён — нажмите «Провести» ещё раз")
            if label in result["done"]:
                result["done"].remove(label)
                result["errors"][label] = "заказ не утверждён"
            _row(job["order_no"], "error", "заказ не утверждён")


# --- Заказ на перевозку ---

def _carrier_party(carrier) -> dict:
    if carrier.kind == "ЮЛ":
        block = {"ИНН": carrier.inn, "Наименование": carrier.name}
        if carrier.kpp:
            block["КПП"] = carrier.kpp
        return {"ЮЛ": block}
    block = {"ИНН": carrier.inn, **_fio(carrier)}
    return {"ИП" if carrier.kind == "ИП" else "ФЛ": block}


def _contacts(phone: Optional[str]) -> dict:
    return {"Телефон": [{"Значение": phone}]} if phone else {}


def transport_payload(s: database.SabySettings, own, carrier, orders, number: str, day: date,
                      weights: Dict[str, Decimal]) -> dict:
    """Заказ на перевозку на весь день: все точки — одним рейсом, как № 44 из кабинета."""
    stamp = day.strftime("%d.%m.%Y")
    places = len(orders)
    weight = sum((weights[o.order_no] for o in orders), Decimal("0"))
    return {
        "Документ": {"Номер": number, "Дата": stamp, "Тип": "Заказ",
                     "СодержаниеОперации": "Предоставление заказа и заявки на перевозку груза автомобильным транспортом"},
        "Файл": {"Составитель": {"Наименование": _composer(own)}, "ВерсияПрограммы": PROGRAM_VERSION},
        "УсловияПеревозки": {
            "КлиматическийРежим.Температура.Минимальная": s.temp_min,
            "КлиматическийРежим.Температура.Максимальная": s.temp_max,
            "ТребованияПоПеревозкеПищевыхПродуктов":
                f"Перевозка в изотермической таре при температуре от {s.temp_min} до {s.temp_max} °C",
            "УказанияНорм": s.sanitary_norms,
        },
        "Грузоотправитель": {"Реквизиты": {"ИП": {"ИНН": own.inn, **_fio(own)}},
                             "Адрес": {"АдресТекст": own.address, "КодСтраны": "643"},
                             "Контакты": _contacts(own.phone)},
        "Грузоперевозчик": {"Реквизиты": _carrier_party(carrier),
                            "Адрес": {"АдресТекст": carrier.address or own.address, "КодСтраны": "643"},
                            "Контакты": _contacts(carrier.phone)},
        "Маршрут": {
            "Отправление": {"КодСтраны": "643", "АдресТекст": s.pickup_address,
                            "ПодачаТС": {"ДатаВремя": f"{stamp}T{s.pickup_time}:00+03:00", "ДатаВремяНаличиеUTC": "1"}},
            "Пункт": [{"КодСтраны": "643", "АдресТекст": o.point.address or o.point.name,
                       "Операция": {"Тип": "Выгрузка", "ДатаВремя": f"{stamp}T{s.unload_time}:00+03:00",
                                    "ДатаВремяНаличиеUTC": "1"}} for o in orders],
            "КонечныйПункт": {"Название": orders[-1].point.address or orders[-1].point.name},
        },
        "ПараметрыТС": {"Тип": s.vehicle_type, "ТипКузова": s.body_type, "ТипПогрузки": s.loading_type,
                        "Грузоподъемность": float(s.capacity_t or 0), "Вместимость": float(s.volume_m3 or 0)},
        "Груз": {"Позиция": [{
            "Наименование": s.cargo_name, "Состояние": s.cargo_state, "ТараКод": TARE_CODE,
            "МетодОпределенияМассы": MASS_METHOD, "РаспределениеПоДлинеПлатформы": "1", "Делимость": "1",
            "Параметры": {
                "КоличествоМест": str(places), "Масса": {"Брутто": _num(weight)},
                "Длина": _num(Decimal(s.bag_length_cm) / 100), "Ширина": _num(Decimal(s.bag_width_cm) / 100),
                "Высота": _num(Decimal(s.bag_height_cm) / 100),
                "Объем": _num((Decimal(str(s.place_volume_m3)) * places).quantize(Decimal("0.001"))),
            },
        }]},
    }


def our_transport(db, day: date) -> Optional[database.SabyDoc]:
    return (db.query(database.SabyDoc)
            .filter(database.SabyDoc.delivery_date == day, database.SabyDoc.kind == "transport",
                    database.SabyDoc.ours.is_(True), database.SabyDoc.state != "Удалён")
            .order_by(database.SabyDoc.id.desc()).first())


def create_transport(day: date, numbers: List[str], carrier_id: int, user: str) -> Dict:
    db = database.SessionLocal()
    try:
        if our_transport(db, day) is not None:
            raise ActionError("На этот день заказ на перевозку уже есть — второй не создаю")
        carrier = db.query(database.Carrier).get(carrier_id)
        if carrier is None or not carrier.is_active:
            raise ActionError("Перевозчик не найден")
        s = get_settings(db)
        own, _ = _parties(db)
        orders = _orders(db, day, numbers)
        saby_sync.step("Вход в СБИС")
        sid = sc.login()
        weights, unknown = cargo_weights(db, orders, s.bag_weight_kg)
        number = str(sc.max_number(sid, sc.TRANSPORT_TYPE) + 1)
        saby_sync.step(f"Создаю заказ на перевозку № {number}")
        file = sc.generate_attachment(sid, TRANSPORT_ATTACH, TRANSPORT_KND, FORMAT_VERSION,
                                      transport_payload(s, own, carrier, orders, number, day, weights))
        doc = sc.write_document(sid, sc.TMS_URL, {
            "Тип": sc.TRANSPORT_TYPE, "Регламент": {"Название": TRANSPORT_RULE},
            # Даже для ИП блок называется «СвЮЛ»: форму собственности СБИС определит по ИНН
            "НашаОрганизация": {"СвЮЛ": {"ИНН": own.inn}}, "Вложение": [{"Файл": file}]})
        row = database.SabyDoc(saby_id=doc["Идентификатор"], kind="transport", delivery_date=day,
                               number=str(doc.get("Номер") or "") or number, state=sc.state(doc) or DRAFT,
                               cargo=s.cargo_name, party=carrier.name, ours=True, created_by_app=True,
                               created_by=user, carrier_id=carrier.id, link=doc.get("СсылкаДляНашаОрганизация"))
        db.add(row)
        s.last_carrier_id = carrier.id
        db.commit()
        notes = [f"Вес не определился, посчитан нулём: {', '.join(unknown)}"] if unknown else []
        total = sum(weights.values(), Decimal("0"))
        return {"done": [f"заказ на перевозку № {row.number}, {_num(total)} кг"], "errors": {}, "notes": notes,
                "doc_ids": [row.saby_id]}
    finally:
        db.close()


# --- ЭТрН ---

def waybill_payload(s, own, buyer, carrier, order, number: str, transport: database.SabyDoc, day: date,
                    weight_kg: Decimal) -> dict:
    stamp = day.strftime("%d.%m.%Y")
    weight = _num(weight_kg)
    own_id = {"ИННФЛ": own.inn}
    receiver = {"ИННЮЛ": buyer.inn, "НаимОрг": buyer.full_name or buyer.name}
    if buyer.kpp:
        receiver["КПП"] = buyer.kpp
    vehicle = {"ТипВлад": "1", "ПарТС": {"Тип": carrier.vehicle_type}}
    if carrier.vehicle_plate:
        vehicle["РегНомер"] = carrier.vehicle_plate
    if carrier.vehicle_model:
        vehicle["ПарТС"]["Марка"] = carrier.vehicle_model
    if carrier.capacity_t:
        vehicle["ПарТС"]["Грузопод"] = _num(carrier.capacity_t)
    if carrier.volume_m3:
        vehicle["ПарТС"]["Вместим"] = _num(carrier.volume_m3)
    carrier_block = {"ИдСв": {}, "Адрес": {"АдрИнф": {"АдрТекст": carrier.address or own.address, "КодСтр": "643"}}}
    if carrier.kind == "ЮЛ":
        party = {"ИННЮЛ": carrier.inn, "НаимОрг": carrier.name}
        if carrier.kpp:
            party["КПП"] = carrier.kpp
        carrier_block["ИдСв"] = {"СвЮЛУч": party}
    else:
        party = {"ИННФЛ": carrier.inn, "ФИО": _fio(carrier)}
        if carrier.ogrn:
            party["ОГРНИП"] = carrier.ogrn
        carrier_block["ИдСв"] = {"СвИП" if carrier.kind == "ИП" else "СвФЛУчаст": party}
    if carrier.phone:
        carrier_block["Контакт"] = {"Тлф": [{"value": carrier.phone}]}
    pickup = {"АдресИнф": {"АдрТекст": s.pickup_address, "КодСтр": "643"}}
    return {WAYBILL_KND: {"Файл": {"Документ": {
        "НаимЭкСубСост": _composer(own),
        "СодИнфГО": {
            "НомЗак": transport.number, "ДатаЗак": stamp, "НомерТрН": number, "ДатаТрН": stamp,
            # Без номера ЯЛ Лавка накладную не подписывает
            "ИнфПол": {"ТекстИнф": [{"Идентиф": "ORDERS", "Значение": order.order_no}]},
            "СвГО": {"ГОЭксп": "0", "РекИдентГО": {
                "ИдСв": {"СвИП": {**own_id, "ФИО": _fio(own)}},
                "Адрес": {"АдрИнф": {"АдрТекст": own.address, "КодСтр": "643"}},
                "Контакт": {"Тлф": [{"value": own.phone}]}}},
            "СвГП": {"РекИдентГП": {"ИдСв": {"СвЮЛУч": receiver},
                                    "Адрес": {"АдрИнф": {"АдрТекст": buyer.address, "КодСтр": "643"}},
                                    **({"Контакт": {"Тлф": [{"value": buyer.phone}]}} if buyer.phone else {})},
                     "АдресДостГр": {"АдресИнф": {"АдрТекст": order.point.address or order.point.name, "КодСтр": "643"}}},
            "СвГруз": {"ОпГруз": [{
                "НаимГруз": s.cargo_name, "СостГруз": s.cargo_state, "ВидТар": TARE_CODE, "КолМестГр": "1",
                "Объем": _num(s.place_volume_m3), "СпУпак": "Термосумка",
                "Габар": {"ДлЗнач": _num(Decimal(s.bag_length_cm) / 100), "ШирЗнач": _num(Decimal(s.bag_width_cm) / 100),
                          "ВысЗнач": _num(Decimal(s.bag_height_cm) / 100)},
                "ПлМасГруз": {"МасБрутЗнач": weight}}]},
            "УказГО": {
                "ЗапрПерегруз": "1", "УкНормПрвз": s.sanitary_norms,
                "СвПА": {"ЛицоПА": "Грузоотправитель",
                         "СпосПерУкПА": "Электронное уведомление перевозчика о переадресовке",
                         "КонтПА": {"Тлф": [{"value": own.phone}]}},
                "КлимРеж": {"ТемпНеНиже": str(s.temp_min), "ТемпНеВыше": str(s.temp_max)}},
            "СвПер": carrier_block,
            "СвВодит": {"ИННФЛ": carrier.inn, "ФИО": _fio(carrier),
                        **({"Тлф": [{"value": carrier.phone}]} if carrier.phone else {})},
            "СвТС": {"ТС": vehicle},
            "СвПогруз": {
                "ЗаявПогр": f"{stamp}T{s.pickup_time}:00+03:00", "КолМестПрием": "1", "МасБрутОтгр": weight,
                "МетОпрМасс": MASS_METHOD, "НалКоорТочВрЗаяв": "1", "НалКоорТочВрФПогр": "1", "НалКоорТочВрФУбыт": "1",
                "ФДатВрПриб": f"{stamp}T{s.pickup_time}:00+03:00", "ФДатВрУбыт": f"{stamp}T{s.departure_time}:00+03:00",
                "ФСостКуз": "Хорошее", "ФСостУп": "Целая", "ФСостТар": "Без повреждений",
                "ФАдресПогр": pickup,
                "СвЛицПогрГр": {"СовпГОП": "1", "ИдентРекГО": dict(own_id)},
                "ВладИнфр": {"СовпГОВ": "1", "ИдентРекГО": dict(own_id)},
            },
        },
    }}}}



def create_waybills(day: date, numbers: List[str], user: str) -> Dict:
    db = database.SessionLocal()
    result = {"done": [], "errors": {}, "notes": [], "skipped": [], "doc_ids": []}
    try:
        transport = our_transport(db, day)
        if transport is None:
            raise ActionError("Сначала нужен заказ на перевозку: накладные ссылаются на его номер")
        # ЭТрН можно делать, как только мы подписали и отправили заказ: подпись
        # перевозчика ждать не нужно (решение владельца 2026-11-10)
        if transport.state == DRAFT:
            raise ActionError("Сначала подпишите заказ на перевозку")
        if transport.state in ("Удалён",) or "Отклон" in (transport.state or ""):
            raise ActionError(f"Заказ на перевозку в состоянии «{transport.state}» — накладные к нему не делаю")
        carrier = db.query(database.Carrier).get(transport.carrier_id) if transport.carrier_id else None
        if carrier is None:
            carrier = next((c for c in db.query(database.Carrier).filter_by(is_active=True)
                            if c.name == transport.party), None)
        if carrier is None:
            raise ActionError("Не понял, кто перевозчик: заказ на перевозку создан не приложением. "
                              "Выберите перевозчика в заказе или создайте накладные в кабинете")
        s = get_settings(db)
        own, buyer = _parties(db)
        have = {d.order_no for d in db.query(database.SabyDoc).filter(
            database.SabyDoc.delivery_date == day, database.SabyDoc.kind == "waybill",
            database.SabyDoc.ours.is_(True), database.SabyDoc.state != "Удалён") if d.order_no}
        orders = []
        for o in _orders(db, day, numbers):
            if o.order_no in have:
                result["skipped"].append(o.point.name)
                _row(o.order_no, "skip", "ЭТрН уже есть")
            else:
                orders.append(o)
        if not orders:
            return result
        weights, unknown = cargo_weights(db, orders, s.bag_weight_kg)
        if unknown:
            result["notes"].append(f"Вес не определился, посчитан нулём: {', '.join(unknown)}")
        saby_sync.step("Вход в СБИС")
        sid = sc.login()
        first = sc.max_number(sid, sc.WAYBILL_TYPE) + 1
        # Номера раздаём заранее — при записи в несколько потоков гонки за номер нет.
        # Всё нужное потокам — простыми значениями, не объектами сессии
        jobs = [{"label": o.point.name, "order_no": o.order_no, "address": o.point.address, "number": str(first + i),
                 "payload": waybill_payload(s, own, buyer, carrier, o, str(first + i), transport, day, weights[o.order_no])}
                for i, o in enumerate(orders)]
        transport_id, cargo_name = transport.saby_id, s.cargo_name
        buyer_box = ({"СвЮЛ": {"ИНН": buyer.inn, "КПП": buyer.kpp}, "Идентификатор": buyer.edo_id}
                     if buyer.edo_id else None)
        own_inn = own.inn

        # 1. Сборка титулов — только чтение, в несколько потоков. Не собрался хоть один —
        #    не создаём ни одной: иначе нумерация пойдёт с дырой
        for job in jobs:
            _row(job["order_no"], "work", "собираю ЭТрН")
        files = sc.pmap(lambda job: sc.generate_attachment(sid, WAYBILL_ATTACH, WAYBILL_KND, FORMAT_VERSION, job["payload"]),
                        jobs, lambda i, n: saby_sync.step(f"Собираю ЭТрН: {i} из {n}", i, n))
        failed = {job["label"]: str(f) for job, f in zip(jobs, files) if isinstance(f, Exception)}
        if failed:
            result["errors"].update(failed)
            for job, f in zip(jobs, files):
                _row(job["order_no"], "error" if isinstance(f, Exception) else "skip",
                     str(f) if isinstance(f, Exception) else "не создана: не собрались другие")
            result["notes"].append("Не собрался титул у части точек — не создано ни одной ЭТрН. Исправьте и повторите")
            return result

        # 2. Запись — по переключателю потоков (по умолчанию по одной)
        total = len(jobs)
        counter = _Counter()

        def write(pair):
            job, file = pair
            _row(job["order_no"], "work", "создаю ЭТрН")
            try:
                document = {"Тип": sc.WAYBILL_TYPE, "Регламент": {"Название": WAYBILL_RULE},
                            "НашаОрганизация": {"СвЮЛ": {"ИНН": own_inn}}, "Вложение": [{"Файл": file}],
                            "ДокументОснование": [{"ВидСвязи": "Обычная связь",
                                                   "Документ": {"Идентификатор": transport_id}}],
                            # Номер ЯЛ и в карточке: кабинет подставляет его в файл при отправке
                            "ДополнительныеПоля": {"ORDERS": job["order_no"]}}
                # Ящик Лавки задаём явно: ЭТрН она принимает в Контуре, а не в своём ящике СБИС
                if buyer_box:
                    document["Контрагент"] = buyer_box
                try:
                    return sc.write_document(sid, sc.TMS_URL, document)
                except sc.SabyError as exc:
                    if sc.is_link_error(exc):
                        raise ActionError(f"{exc}. Накладная могла создаться — «Обновить из СБИС» и проверьте, "
                                          "прежде чем создавать снова") from exc
                    raise
            finally:
                saby_sync.step(f"Создаю ЭТрН: {counter.next()} из {total}", counter.value, total)

        pairs = list(zip(jobs, files))
        # В базу пишет только этот поток; созданные сохраняются, даже если другие упали
        for (job, _), doc in zip(pairs, sc.pmap_writes(write, pairs, on_brake=_brake(result))):
            if isinstance(doc, Exception):
                result["errors"][job["label"]] = str(doc)
                _row(job["order_no"], "error", str(doc))
                continue
            db.add(database.SabyDoc(saby_id=doc["Идентификатор"], kind="waybill", delivery_date=day,
                                    number=str(doc.get("Номер") or "") or job["number"], state=sc.state(doc) or DRAFT,
                                    order_no=job["order_no"], cargo=cargo_name, parent_id=transport_id,
                                    address=job["address"], ours=True, created_by_app=True, created_by=user,
                                    read_at=datetime.utcnow(), link=doc.get("СсылкаДляНашаОрганизация")))
            db.commit()
            result["done"].append(job["label"])
            result["doc_ids"].append(doc["Идентификатор"])
            _row(job["order_no"], "ok", "создана")
        return result
    finally:
        db.close()


# --- Подпись в браузере ---
#
# Ключ на Рутокене не извлекается, поэтому подписывает браузер через КриптоПро,
# а сервер готовит документ и отправляет готовую подпись. Подготовка и отправка
# должны идти в одной сессии СБИС — её держим здесь под одноразовым ключом.

SIGN_TTL = timedelta(minutes=15)
_SIGNING: Dict[str, dict] = {}
# УПД уходит шагом «Отправка» реализации — по истории завершённых реализаций, как в ka-webapp
UPD_STEP = ("Отправка", "Отправить")
UPD_DEADLINE_DAYS = 5     # на отправку УПД после отгрузки — пять дней
# вид → (тип документа, предпочтительные переходы, адрес сервиса, заранее известный шаг)
KINDS = {"transport": (sc.TRANSPORT_TYPE, ORDER_ACTIONS, sc.TMS_URL, None),
         "waybill": (sc.WAYBILL_TYPE, WAYBILL_ACTIONS, sc.TMS_URL, None),
         "upd": (sc.SHIPMENT_TYPE, (), sc.DOCS_URL, UPD_STEP),
         # Самокат: свои заказ на перевозку и ЭТрН (samokat_transport), подписываются так же
         "sm_transport": (sc.TRANSPORT_TYPE, ORDER_ACTIONS, sc.TMS_URL, None),
         "sm_waybill": (sc.WAYBILL_TYPE, WAYBILL_ACTIONS, sc.TMS_URL, None),
         # Реализация Самоката с УПД: черновик уходит тем же шагом «Отправка», но с подписью —
         # УПД у Самоката идёт вместе с реализацией. Карточку не открываем (шаг известен заранее)
         "sm_upd": (sc.SHIPMENT_TYPE, (), sc.DOCS_URL, UPD_STEP),
         # Заказ Самоката: «Утверждение» → «Утвердить», если СБИС требует подписи ответа на заказ
         "sm_order": (sc.ORDER_TYPE, ("Утвердить",), sc.DOCS_URL, None)}


def samokat_drafts(db, day: date) -> List[database.SabyDoc]:
    """Черновики реализаций Самоката, созданные приложением: только их и подписываем.
    Чужие (сделанные в кабинете руками) не трогаем — как у Лавки."""
    # По идентификатору реализации, не по номеру заказа: если Самокат прислал на день второй
    # набор заказов, точка у нас связана с одним номером УР-, а реализация — с другим
    return [d for d, _ in samokat_draft_points(db, day)]


def samokat_draft_points(db, day: date) -> List[Tuple[database.SabyDoc, str]]:
    """Черновик и номер заказа точки у нас: он может отличаться от номера заказа черновика."""
    ours = {o.shipment_id: o.order_no for o in db.query(database.SamokatOrder).filter(
        database.SamokatOrder.delivery_date == day, database.SamokatOrder.shipment_created_by.isnot(None),
        database.SamokatOrder.cancelled_at.is_(None))}
    return [(d, ours[d.saby_id]) for d in db.query(database.SabyDoc).filter(
        database.SabyDoc.delivery_date == day, database.SabyDoc.kind == "sm_shipment",
        database.SabyDoc.state == DRAFT) if d.saby_id in ours]


def samokat_draft_waybills(db, day: date) -> List[Tuple[database.SabyDoc, str]]:
    """Черновики ЭТрН Самоката и номер заказа точки у нас; отменённых точек здесь нет."""
    from src import samokat_transport as st
    orders = db.query(database.SamokatOrder).filter(database.SamokatOrder.delivery_date == day).all()
    docs = db.query(database.SabyDoc).filter(
        database.SabyDoc.delivery_date == day, database.SabyDoc.kind == "sm_waybill",
        database.SabyDoc.ours.is_(True), database.SabyDoc.state == DRAFT).all()
    owners = st.waybill_owners(docs, orders)
    return [(d, owners[d.saby_id].order_no if d.saby_id in owners else d.order_no) for d in docs
            if d.saby_id not in owners or owners[d.saby_id].cancelled_at is None]


def upd_ready(doc: database.SabyDoc) -> bool:
    """Реализация ждёт УПД: Лавка прислала акт приёмки, а УПД ещё не уходил.

    Признак — вложения из списка, не состояние: при расхождениях по приёмке СБИС
    пишет «Состояние не определено», а УПД по таким тоже отправляют.
    """
    kinds = set((doc.attachments or "").split(","))
    return doc.state != "Удалён" and "АктПриемки" in kinds and "УпдСчфДоп" not in kinds


def sign_targets(db, day: date, kind: str, numbers: List[str]) -> List[database.SabyDoc]:
    """Что подписывать: наши черновики нужного вида за день (по выбранным точкам для ЭТрН),
    для УПД — наши реализации с актом приёмки и без отправленного УПД."""
    if kind == "sm_order":
        docs = [d for d in db.query(database.SabyDoc).filter(
            database.SabyDoc.delivery_date == day, database.SabyDoc.kind == "sm_order",
            database.SabyDoc.state != "Удалён") if "ПодтверждениеЗаказа" not in (d.attachments or "")]
        off = {o.order_no for o in db.query(database.SamokatOrder).filter(
            database.SamokatOrder.delivery_date == day, database.SamokatOrder.cancelled_at.isnot(None))}
        docs = [d for d in docs if d.order_no not in off]
        return [d for d in docs if d.order_no in set(numbers)] if numbers else docs
    if kind == "sm_upd":
        # Страница шлёт номера заказов точек — сверяем и с ними, и с номером заказа черновика
        pairs = samokat_draft_points(db, day)
        return [d for d, point in pairs if d.order_no in set(numbers) or point in set(numbers)] if numbers \
            else [d for d, _ in pairs]
    if kind == "sm_waybill":
        return [d for d, point in samokat_draft_waybills(db, day)
                if not numbers or d.order_no in set(numbers) or point in set(numbers)]
    if kind == "upd":
        docs = [d for d in db.query(database.SabyDoc).filter(
            database.SabyDoc.delivery_date == day, database.SabyDoc.kind == "shipment",
            database.SabyDoc.ours.is_(True)) if upd_ready(d)]
        return [d for d in docs if d.order_no in set(numbers)] if numbers else docs
    query = db.query(database.SabyDoc).filter(database.SabyDoc.delivery_date == day, database.SabyDoc.kind == kind,
                                              database.SabyDoc.ours.is_(True), database.SabyDoc.state == DRAFT)
    docs = query.all()
    if kind == "waybill" and numbers:
        docs = [d for d in docs if d.order_no in set(numbers)]
    return docs


def prepare_signing(day: date, kind: str, numbers: List[str], thumbprint: str) -> Dict:
    if kind not in KINDS:
        raise ActionError("Неизвестный вид документа")
    doc_type, preferred, url, fixed = KINDS[kind]
    db = database.SessionLocal()
    try:
        targets = sign_targets(db, day, kind, numbers)
        if not targets:
            raise ActionError("УПД отправлять нечего: нет реализаций с актом приёмки — обновите из СБИС"
                              if kind == "upd" else "Подписывать нечего: черновиков нет — сначала «Создать»")
        ids = {d.saby_id: (d.number, d.order_no) for d in targets}
    finally:
        db.close()
    sid = sc.login()
    documents, skipped = [], {}
    if kind == "upd":
        # Перепроверяем по свежему списку: подписываем только то, что и сейчас ждёт УПД,
        # а не ушедшее минуту назад руками. Реализации не открываем — только список
        fresh = {i["Идентификатор"]: i for i in sc.list_documents(sid, sc.DOCS_URL, sc.SHIPMENT_TYPE, start=day, end=day)}
        for saby_id, (number, _) in list(ids.items()):
            item = fresh.get(saby_id)
            if item is None and number:
                item = next((c for c in sc.list_documents(sid, sc.DOCS_URL, sc.SHIPMENT_TYPE, mask=number, pages=1)
                             if c["Идентификатор"] == saby_id), None)
            kinds = set(sc.attachments(item or {}))
            if item is None or item.get("Удален") == "Да" or "УпдСчфДоп" in kinds or "АктПриемки" not in kinds:
                skipped[f"№ {number}"] = "уже не ждёт УПД — обновите из СБИС"
                ids.pop(saby_id)
    if kind == "sm_upd":
        # Самокат: подписываем только то, что и сейчас черновик с нашим УПД — по свежему списку
        fresh = {i["Идентификатор"]: i for i in sc.list_documents(sid, sc.DOCS_URL, sc.SHIPMENT_TYPE, start=day, end=day)}
        for saby_id, (number, _) in list(ids.items()):
            item = fresh.get(saby_id)
            if item is None or item.get("Удален") == "Да" or sc.state(item) != DRAFT or not sc.attachments(item):
                skipped[f"№ {number}"] = "уже не черновик с УПД — обновите из СБИС"
                ids.pop(saby_id)
    # Шаги подписи из карточек — чтения, в несколько потоков; ПодготовитьДействие — запись,
    # по одному документу; файлы к подписи скачиваем снова в несколько потоков
    order = list(ids.items())
    steps = sc.pmap(lambda pair: sc.sign_step(sid, url, pair[0], doc_type, preferred, fixed), order)
    prepared = []
    for (saby_id, (number, _)), step in zip(order, steps):
        try:
            if isinstance(step, Exception):
                raise step
            stage, action = step
            prepared.append((saby_id, stage, action, sc.prepare_action(sid, url, saby_id, stage, action, thumbprint)))
        except sc.SabyError as exc:
            skipped[f"№ {number}"] = str(exc)
    links = [f for *_, files in prepared for f in files]
    raws = dict(zip([f["id"] for f in links], sc.pmap(lambda f: sc.fetch(sid, f["link"]), links)))
    for saby_id, stage, action, files in prepared:
        failed = next((raws[f["id"]] for f in files if isinstance(raws[f["id"]], Exception)), None)
        if failed is not None:
            skipped[f"№ {ids[saby_id][0]}"] = str(failed)
            continue
        documents.append({"id": saby_id, "stage": stage, "action": action,
                          "files": [{"id": f["id"], "name": f["name"], "data": base64.b64encode(raws[f["id"]]).decode()}
                                    for f in files]})
    if not documents:
        raise ActionError(next(iter(skipped.values()), "нечего подписывать"))
    now = datetime.now(timezone.utc)
    for token in [t for t, v in _SIGNING.items() if now - v["at"] > SIGN_TTL]:
        _SIGNING.pop(token, None)
    token = secrets.token_urlsafe(16)
    _SIGNING[token] = {"at": now, "sid": sid, "thumbprint": thumbprint, "day": day, "kind": kind, "url": url,
                       "docs": {d["id"]: {"stage": d["stage"], "action": d["action"],
                                          "files": {f["id"] for f in d["files"]}} for d in documents}}
    return {"token": token, "documents": [{"id": d["id"], "files": d["files"]} for d in documents], "skipped": skipped}


def send_signing(token: str, signatures: Dict[str, str]) -> Dict:
    item = _SIGNING.pop(token, None)
    if item is None or datetime.now(timezone.utc) - item["at"] > SIGN_TTL:
        raise ActionError("Подготовка устарела — нажмите «Подписать» ещё раз")
    sent, errors = [], {}
    for doc_id, doc in item["docs"].items():
        if not doc["files"] <= set(signatures):
            errors[doc_id] = "подписаны не все файлы документа"
            continue
        try:
            sc.send_signed(item["sid"], item["url"], doc_id, doc["stage"], doc["action"], item["thumbprint"],
                           {fid: signatures[fid] for fid in doc["files"]})
            sent.append(doc_id)
        except sc.SabyError as exc:
            errors[doc_id] = str(exc)
    db = database.SessionLocal()
    try:
        names = {d.saby_id: f"№ {d.number}" for d in db.query(database.SabyDoc).filter(database.SabyDoc.saby_id.in_(list(item["docs"])))}
        if item["kind"] in ("transport", "sm_transport") and sent:
            # Отправили перевозчику — с этой минуты ждём его подпись
            s = get_settings(db)
            for d in db.query(database.SabyDoc).filter(database.SabyDoc.saby_id.in_(sent)):
                d.next_check_at = datetime.utcnow() + timedelta(minutes=s.poll_minutes or 20)
            db.commit()
    finally:
        db.close()
    return {"day": item["day"], "kind": item["kind"], "sent": [names.get(i, i) for i in sent],
            "errors": {names.get(i, i): e for i, e in errors.items()}}


# --- Ждём подпись перевозчика ---

WAIT_DAYS = 3   # заказ, не подписанный через 3 дня после поставки, уже не ждём — его разбирают руками


def waiting_transports(db) -> List[database.SabyDoc]:
    """Наши заказы на перевозку, ушедшие перевозчику и ещё не подписанные им."""
    since = sheet_sync.local_now().date() - timedelta(days=WAIT_DAYS)
    return [d for d in db.query(database.SabyDoc).filter(database.SabyDoc.kind.in_(("transport", "sm_transport")),
                                                         database.SabyDoc.ours.is_(True),
                                                         database.SabyDoc.delivery_date >= since)
            if d.state not in sc.FINISHED and d.state not in (DRAFT, "Удалён", None, "")
            and "Отклон" not in (d.state or "") and "Ошибк" not in (d.state or "")]


def check_transport(doc_id: str) -> Optional[str]:
    """Перечитать состояние одного заказа на перевозку из списка за его день."""
    db = database.SessionLocal()
    try:
        doc = db.query(database.SabyDoc).filter_by(saby_id=doc_id).first()
        if doc is None:
            return None
        sid = sc.login()
        for item in sc.list_documents(sid, sc.TMS_URL, sc.TRANSPORT_TYPE, start=doc.delivery_date, end=doc.delivery_date):
            if item["Идентификатор"] == doc_id:
                doc.state = sc.state(item) or doc.state
                break
        s = get_settings(db)
        doc.checked_at = datetime.utcnow()
        # Подписал — по этому дню больше не спрашиваем; другие дни ждут своё
        doc.next_check_at = None if doc.state in sc.FINISHED else datetime.utcnow() + timedelta(minutes=s.poll_minutes or 20)
        db.commit()
        return doc.state
    finally:
        db.close()


def poll_due() -> None:
    """Раз в минуту из планировщика: проверить те заказы, чей срок подошёл."""
    if not sc.configured() or saby_sync.busy():
        return
    db = database.SessionLocal()
    try:
        now = datetime.utcnow()
        due = [d.saby_id for d in waiting_transports(db) if d.next_check_at is None or d.next_check_at <= now]
    finally:
        db.close()
    for doc_id in due:
        try:
            check_transport(doc_id)
        except sc.SabyError as exc:
            logger.warning(f"Проверка подписи перевозчика не удалась: {exc}")


def sync_schedule(s: database.SabySettings):
    """Расписание автообновления в том виде, который понимает sheet_sync.is_due."""
    from types import SimpleNamespace
    return SimpleNamespace(enabled=bool(s.sync_enabled), weekdays=s.sync_weekdays or "0,1,2,3,4,5,6",
                           start_time=s.sync_start_time or "07:00", end_time=s.sync_end_time or "21:00",
                           interval_minutes=s.sync_interval_minutes or 30)


def sync_summary(s: database.SabySettings) -> str:
    plan = sync_schedule(s)
    if not plan.enabled:
        return "выключено"
    days = sheet_sync._weekdays(plan)
    return (f"{sheet_sync._weekdays_text(days)}, {sheet_sync._interval_text(plan.interval_minutes)}, "
            f"{plan.start_time}–{plan.end_time}")


def auto_sync_due() -> None:
    """Подошёл срок по расписанию — перечитать ближайшие дни поставки.

    Срок отмечаем до запуска: если СБИС недоступен, следующая попытка будет в свой
    срок, а не каждую минуту. Если идёт ручная операция, срок не отмечаем и ждём её.
    """
    if not sc.configured() or saby_sync.busy():
        return
    db = database.SessionLocal()
    try:
        s = get_settings(db)
        now = sheet_sync.local_now()
        if not sheet_sync.is_due(sync_schedule(s), s.sync_last_at, now):
            return
        days = saby_sync.auto_days(db)
        s.sync_last_at = now
        if not days:
            s.sync_last_result = "ближайших поставок нет"
        db.commit()
    finally:
        db.close()
    if days:
        saby_sync.start_auto(days)


_poller_started = False


def load_limits() -> None:
    """Потоки СБИС из админ-панели — при старте приложения."""
    db = database.SessionLocal()
    try:
        s = get_settings(db)
        sc.set_limits(s.read_parallel or sc.SABY_PARALLEL, s.write_parallel or 1)
    except Exception as exc:
        logger.warning(f"Потоки СБИС не прочитались, беру по умолчанию: {exc}")
    finally:
        db.close()


def start_poller() -> None:
    global _poller_started
    if _poller_started:
        return
    _poller_started = True
    load_limits()

    def loop():
        while True:
            try:
                auto_sync_due()
            except Exception as exc:
                logger.error(f"Ошибка автообновления СБИС: {exc}", exc_info=True)
            # Подпись перевозчика отдельно не опрашиваем (просьба владельца 17.11):
            # состояние заказа на перевозку перечитывает автообновление дня
            time.sleep(60)

    threading.Thread(target=loop, name="saby-poll", daemon=True).start()
