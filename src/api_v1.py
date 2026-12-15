import re
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status, Response
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing import List
from datetime import timedelta
from urllib.parse import quote

from src import barcodes, crud, schemas, auth, sheet_sync
from src.database import get_db

# Импорт для работы с Google Sheets напрямую через API
import gspread
from src.service import AppConfig, GoogleSheetClient, parse_dish_name

router = APIRouter()

# --- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ---

def product_title(product) -> str:
    """Короткое имя товара: правка из карточки или название из таблицы без состава."""
    return product.display_name or parse_dish_name(product.name_from_sheet or "")[0]

def extract_spreadsheet_id(url: str) -> str:
    """Извлекает уникальный ID таблицы из её URL."""
    match = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", url)
    if not match:
        raise HTTPException(status_code=400, detail="Неверный формат URL Google Таблицы")
    return match.group(1)

# --- АВТОРИЗАЦИЯ ---

@router.post("/auth/login", tags=["Авторизация"])
async def login_for_access_token(
    response: Response,
    form_data: OAuth2PasswordRequestForm = Depends(), 
    db: Session = Depends(get_db)
):
    """Выполняет вход в систему и устанавливает защищенную Cookie."""
    user = crud.get_user_by_login(db, login=form_data.username)
    if not user or not crud.verify_password(form_data.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Неверный логин или пароль",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    access_token_expires = timedelta(minutes=auth.ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = auth.create_access_token(
        data={"sub": user.login}, expires_delta=access_token_expires
    )
    
    # Установка HttpOnly Cookie для защиты от XSS атак
    response.set_cookie(
        key="access_token", 
        value=access_token, 
        httponly=True, 
        max_age=auth.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        samesite="lax"
    )
    
    return {"status": "ok", "role": user.role}

@router.post("/auth/logout", tags=["Авторизация"])
async def logout(response: Response):
    """Удаляет Cookie авторизации (выход из системы)."""
    response.delete_cookie("access_token")
    return {"status": "ok"}

@router.get("/users/me", response_model=schemas.User, tags=["Пользователи"])
async def read_users_me(current_user: schemas.User = Depends(auth.get_current_user)):
    """Возвращает данные текущего авторизованного пользователя."""
    return current_user

# --- УПРАВЛЕНИЕ ПОЛЬЗОВАТЕЛЯМИ (Только для админов) ---

@router.get("/users/", response_model=List[schemas.User], tags=["Администрирование: Пользователи"])
def read_users(db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    return crud.get_users(db)

@router.post("/users/", response_model=schemas.User, tags=["Администрирование: Пользователи"])
def create_user(user: schemas.UserCreate, db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    if crud.get_user_by_login(db, login=user.login):
        raise HTTPException(status_code=400, detail="Этот логин уже занят")
    return crud.create_user(db=db, user=user)

@router.put("/users/{user_id}", response_model=schemas.User, tags=["Администрирование: Пользователи"])
def update_user(user_id: int, user: schemas.UserUpdate, db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    db_user = crud.update_user(db, user_id=user_id, user_data=user)
    if not db_user:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    return db_user

@router.delete("/users/{user_id}", tags=["Администрирование: Пользователи"])
def delete_user(user_id: int, db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    if not crud.delete_user(db, user_id=user_id):
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    return {"ok": True}

# --- УПРАВЛЕНИЕ КАТЕГОРИЯМИ ---

@router.post("/categories/", response_model=schemas.Category, tags=["Категории"])
def create_category(category: schemas.CategoryCreate, db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    return crud.create_category(db=db, category=category)

@router.get("/categories/", response_model=List[schemas.Category], tags=["Категории"])
def read_categories(db: Session = Depends(get_db)):
    """Публичный список категорий для фильтров."""
    return crud.get_categories(db)

@router.put("/categories/{category_id}", response_model=schemas.Category, tags=["Категории"])
def update_category(category_id: int, category: schemas.CategoryCreate, db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    db_category = crud.update_category(db, category_id=category_id, category_data=category)
    if not db_category:
        raise HTTPException(status_code=404, detail="Категория не найдена")
    return db_category

@router.delete("/categories/{category_id}", tags=["Категории"])
def delete_category(category_id: int, db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    try:
        if not crud.delete_category(db, category_id=category_id):
            raise HTTPException(status_code=404, detail="Категория не найдена")
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

# --- УПРАВЛЕНИЕ ПРОДУКТАМИ ---

@router.get("/products/", response_model=List[schemas.Product], tags=["Продукты"])
def read_products(db: Session = Depends(get_db)):
    return crud.get_products(db)

@router.get("/products/barcode/generate", tags=["Продукты"])
def generate_barcode(db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    """Подбирает свободный внутренний EAN-13. В базу не пишет: код сохранится вместе с карточкой."""
    for _ in range(10):
        code = barcodes.generate()
        if crud.get_product_by_barcode(db, code) is None:
            return {"code": code}
    raise HTTPException(status_code=500, detail="Не удалось подобрать свободный штрих-код")

def checked_product_fields(db: Session, data: schemas.ProductFields, product_id: int = None) -> dict:
    """Проверяет поля карточки и возвращает значения для записи в базу."""
    barcode = None
    if data.barcode and data.barcode.strip():
        barcode = barcodes.normalize(data.barcode)
        if barcode is None:
            raise HTTPException(status_code=400, detail="Штрих-код должен быть корректным EAN-13: 13 цифр с верной контрольной цифрой")
        duplicate = crud.get_product_by_barcode(db, barcode)
        if duplicate and duplicate.id != product_id:
            raise HTTPException(status_code=409, detail=f"Этот штрих-код уже занят: {product_title(duplicate)}")
    if data.weight_grams is not None and not 0 < data.weight_grams <= 100000:
        raise HTTPException(status_code=400, detail="Вес должен быть от 1 до 100000 граммов")
    nutrients = [value for value in (data.protein, data.fat, data.carbs) if value is not None]
    if any(value < 0 for value in nutrients) or sum(nutrients) > 100:
        raise HTTPException(status_code=400, detail="Белков, жиров и углеводов вместе не может быть больше 100 г на 100 г, и они не могут быть меньше нуля")
    return {
        "composition": (data.composition or "").strip() or None,
        "barcode": barcode,
        "weight_grams": data.weight_grams,
        "protein": data.protein,
        "fat": data.fat,
        "carbs": data.carbs,
    }

@router.post("/products/", response_model=schemas.Product, tags=["Продукты"])
def create_product(data: schemas.ProductCreate, db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    name = data.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Укажите название товара")
    if crud.get_product_by_name(db, name):
        raise HTTPException(status_code=409, detail="Товар с таким названием уже есть")
    fields = checked_product_fields(db, data)
    try:
        return crud.create_product(db, name, created_by=admin.full_name or admin.login, category_ids=data.category_ids, **fields)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Название или штрих-код уже заняты другим товаром")

@router.put("/products/{product_id}", response_model=schemas.Product, tags=["Продукты"])
def update_product(product_id: int, data: schemas.ProductUpdate, db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    fields = checked_product_fields(db, data, product_id)
    display_name = (data.display_name or "").strip() or None
    current = crud.get_product(db, product_id)
    # У ручного товара нет названия из таблицы, к которому можно вернуться
    if current and not current.name_from_sheet and not display_name:
        raise HTTPException(status_code=400, detail="Укажите название товара")
    try:
        product = crud.update_product(
            db, product_id,
            category_ids=data.category_ids,
            display_name=display_name,
            **fields,
        )
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Этот штрих-код уже занят другим товаром")
    if not product:
        raise HTTPException(status_code=404, detail="Продукт не найден")
    return product

@router.put("/products/{product_id}/hidden", response_model=schemas.Product, tags=["Продукты"])
def set_product_hidden(product_id: int, data: schemas.ProductHidden, db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    product = crud.get_product(db, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Продукт не найден")
    product.is_hidden = data.hidden
    db.commit()
    db.refresh(product)
    return product

# Тумблер «Учитывать в расчётах Самоката»: меняет только цифры страницы заказов
@router.put("/products/{product_id}/samokat-counted", response_model=schemas.Product, tags=["Продукты"])
def set_product_samokat_counted(product_id: int, data: schemas.ProductSamokatCounted, db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    product = crud.get_product(db, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Продукт не найден")
    product.samokat_excluded = not data.counted
    db.commit()
    db.refresh(product)
    return product

@router.delete("/products/{product_id}", tags=["Продукты"])
def delete_product(product_id: int, db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    if not crud.delete_product(db, product_id):
        raise HTTPException(status_code=404, detail="Продукт не найден")
    return {"ok": True}

@router.get("/products/{product_id}/barcode.png", tags=["Продукты"])
def product_barcode_png(product_id: int, download: bool = False, db: Session = Depends(get_db), user: schemas.User = Depends(auth.get_current_user)):
    product = crud.get_product(db, product_id)
    if not product or not product.barcode:
        raise HTTPException(status_code=404, detail="Штрих-код не задан")
    headers = {}
    if download:
        safe_name = re.sub(r'[\\/:*?"<>|\r\n]', "", f"{product_title(product)} - {product.barcode}")
        headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(safe_name)}.png"
    return Response(barcodes.render_png(product.barcode), media_type="image/png", headers=headers)

# --- СИНХРОНИЗАЦИЯ С ТАБЛИЦЕЙ ---

@router.get("/sync/status", tags=["Синхронизация"])
def sync_status(db: Session = Depends(get_db), user: schemas.User = Depends(auth.get_current_user)):
    return sheet_sync.get_status(db)

# Кнопка есть у всех: менеджеру тоже нужны свежие заказы, а данные здесь только читаются из таблицы
@router.post("/sync", tags=["Синхронизация"])
def sync_now(db: Session = Depends(get_db), user: schemas.User = Depends(auth.get_current_user)):
    if not crud.get_active_google_config(db):
        raise HTTPException(status_code=400, detail="Настройте таблицу в админ-панели.")
    added = sheet_sync.run_sync()
    db.expire_all()  # синхронизация шла в своей сессии
    return {"added": added, **sheet_sync.get_status(db)}

@router.put("/sync/settings", tags=["Синхронизация"])
def update_sync_settings(data: schemas.SyncSettingsUpdate, db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    if data.start_time >= data.end_time:
        raise HTTPException(status_code=400, detail="Начало должно быть раньше конца")
    settings = sheet_sync.get_settings(db)
    settings.enabled = data.enabled
    settings.interval_minutes = data.interval_minutes
    settings.start_time = data.start_time
    settings.end_time = data.end_time
    settings.weekdays = ",".join(str(day) for day in data.weekdays)
    db.commit()
    return sheet_sync.get_status(db)

# --- УПРАВЛЕНИЕ GOOGLE ТАБЛИЦАМИ ---

@router.post("/google/inspect", tags=["Администрирование: Google"])
async def inspect_spreadsheet(request: schemas.SpreadsheetUrlRequest, admin: schemas.User = Depends(auth.admin_only)):
    """Проверяет доступ к новой таблице и возвращает список её листов."""
    spreadsheet_id = extract_spreadsheet_id(request.url)
    try:
        config = AppConfig()
        client = GoogleSheetClient(config).get_client()
        sh = client.open_by_key(spreadsheet_id)
        return {
            "spreadsheet_id": spreadsheet_id,
            "title": sh.title,
            "worksheets": [ws.title for ws in sh.worksheets()]
        }
    except Exception as e:
        if "PERMISSION_DENIED" in str(e):
             raise HTTPException(status_code=403, detail="Доступ запрещен. Дайте права доступа на почту сервисного аккаунта.")
        raise HTTPException(status_code=400, detail=f"Ошибка Google Sheets: {str(e)}")

@router.get("/google/configs/", response_model=List[schemas.GoogleConfig], tags=["Администрирование: Google"])
def read_google_configs(db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    return crud.get_google_configs(db)

@router.post("/google/configs/", response_model=schemas.GoogleConfig, tags=["Администрирование: Google"])
def create_google_config(config: schemas.GoogleConfigCreate, db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    return crud.create_google_config(db, config)

@router.put("/google/configs/{config_id}/activate", response_model=schemas.GoogleConfig, tags=["Администрирование: Google"])
def activate_google_config(config_id: int, background_tasks: BackgroundTasks, db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    config = crud.activate_google_config(db, config_id)
    if not config:
        raise HTTPException(status_code=404, detail="Конфигурация не найдена")
    background_tasks.add_task(sheet_sync.run_sync)  # снимок прежней таблицы больше не подходит
    return config

@router.delete("/google/configs/{config_id}", tags=["Администрирование: Google"])
def delete_google_config(config_id: int, db: Session = Depends(get_db), admin: schemas.User = Depends(auth.admin_only)):
    if not crud.delete_google_config(db, config_id):
        raise HTTPException(status_code=404, detail="Конфигурация не найдена")
    return {"ok": True}
