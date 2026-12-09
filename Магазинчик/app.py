
import os
import json
import uuid
import hashlib
import hmac
from functools import wraps
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import psycopg
import requests

from psycopg.rows import dict_row
from psycopg.errors import UniqueViolation
from flask import (
    Flask, render_template, request, jsonify,
    redirect, url_for, session, flash, make_response
)
from werkzeug.security import (
    generate_password_hash, check_password_hash
)
from werkzeug.utils import secure_filename


# =========================================================
# SETTINGS
# =========================================================

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DATABASE_URL = os.environ.get("DATABASE_URL")
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(32).hex()

# Cloudflare Worker
CLOUDFLARE_WORKER_URL = os.environ.get("CLOUDFLARE_WORKER_URL")
SHOP_SECRET = os.environ.get("SHOP_SECRET")

TELEGRAM_CHAT_IDS = [
    "958571482",
    "1417232861",
    "507493831",
]

# T-Bank
TBANK_TERMINAL_KEY = os.environ.get("TBANK_TERMINAL_KEY")
TBANK_PASSWORD = os.environ.get("TBANK_PASSWORD")
TBANK_API_TOKEN = os.environ.get("TBANK_API_TOKEN")

TBANK_API_URL = "https://securepay.tinkoff.ru/v2/Init"
TBANK_NOTIFICATION_URL = os.environ.get(
    "TBANK_NOTIFICATION_URL",
    "https://agflowers.duckdns.org/tbank/notification"
)
TBANK_SUCCESS_URL = "https://agflowers.duckdns.org/payment/success"
TBANK_FAIL_URL = "https://agflowers.duckdns.org/payment/fail"

UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get(
    "COOKIE_SECURE", "true"
).lower() == "true"

ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}


# =========================================================
# DATABASE
# =========================================================

def get_db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")

    return psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
        connect_timeout=15,
        sslmode="require",
    )


def init_db():
    conn = get_db()

    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS admins (
                    id BIGSERIAL PRIMARY KEY,
                    username TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS products (
                    id BIGSERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    price NUMERIC(12, 2) NOT NULL DEFAULT 0,
                    image TEXT DEFAULT '',
                    emoji TEXT DEFAULT '🌸',
                    available INTEGER NOT NULL DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    id BIGSERIAL PRIMARY KEY,
                    name TEXT,
                    phone TEXT,
                    address TEXT,
                    items TEXT,
                    total NUMERIC(12, 2) DEFAULT 0,
                    status TEXT DEFAULT 'Новый',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Payment fields for existing and new databases
            cur.execute("""
                ALTER TABLE orders
                ADD COLUMN IF NOT EXISTS payment_id TEXT
            """)
            cur.execute("""
                ALTER TABLE orders
                ADD COLUMN IF NOT EXISTS payment_url TEXT
            """)
            cur.execute("""
                ALTER TABLE orders
                ADD COLUMN IF NOT EXISTS payment_status TEXT
            """)
            cur.execute("""
                ALTER TABLE orders
                ADD COLUMN IF NOT EXISTS paid_at TIMESTAMP
            """)

        conn.commit()

        count = conn.execute(
            "SELECT COUNT(*) AS count FROM products"
        ).fetchone()["count"]

        if count == 0:
            default_products = [
                (
                    "Красные розы",
                    "Красивый букет из свежих красных роз.",
                    3500,
                    "/static/image/rose.png.jpg",
                    "🌹",
                    1,
                ),
                (
                    "Весенний букет",
                    "Нежный букет из весенних цветов.",
                    2500,
                    "",
                    "🌷",
                    1,
                ),
                (
                    "Нежный букет",
                    "Идеальный подарок для любимого человека.",
                    3000,
                    "",
                    "🌸",
                    1,
                ),
                (
                    "Большой букет",
                    "Роскошный букет для особого случая.",
                    5000,
                    "",
                    "💐",
                    1,
                ),
            ]

            with conn.cursor() as cur:
                cur.executemany("""
                    INSERT INTO products
                    (name, description, price, image, emoji, available)
                    VALUES (%s, %s, %s, %s, %s, %s)
                """, default_products)

            conn.commit()

        username = os.environ.get("ADMIN_USERNAME")
        password = os.environ.get("ADMIN_PASSWORD")

        if username and password:
            existing = conn.execute(
                "SELECT id FROM admins WHERE username = %s",
                (username,),
            ).fetchone()

            if not existing:
                conn.execute("""
                    INSERT INTO admins (username, password_hash)
                    VALUES (%s, %s)
                """, (
                    username,
                    generate_password_hash(password),
                ))
                conn.commit()

        print("Database is ready.")

    finally:
        conn.close()


# =========================================================
# TELEGRAM
# =========================================================

def send_telegram_message(message):
    if not CLOUDFLARE_WORKER_URL or not SHOP_SECRET:
        print("Telegram Worker URL or secret is missing.")
        return 0

    sent_count = 0

    for chat_id in TELEGRAM_CHAT_IDS:
        try:
            response = requests.post(
                CLOUDFLARE_WORKER_URL,
                headers={"X-Shop-Secret": SHOP_SECRET},
                json={
                    "chat_id": chat_id,
                    "message": message,
                },
                timeout=20,
            )

            result = response.json()

            if response.ok and result.get("ok") is True:
                sent_count += 1
            else:
                print(
                    f"Telegram Worker error for {chat_id}:",
                    result,
                )

        except (requests.RequestException, ValueError) as exc:
            print(
                f"Telegram connection error for {chat_id}:",
                exc,
            )

    return sent_count


# =========================================================
# T-BANK SIGNATURE
# =========================================================

def tbank_token(data):
    """
    Classic T-Bank signature:
    - top-level scalar fields only
    - exclude Token
    - add Password
    - sort keys
    - concatenate values
    - SHA-256
    """

    if not TBANK_PASSWORD:
        raise RuntimeError("TBANK_PASSWORD is not configured")

    values = {}

    for key, value in data.items():
        if key == "Token":
            continue

        if isinstance(value, (dict, list, tuple)):
            continue

        if value is None:
            continue

        values[key] = value

    values["Password"] = TBANK_PASSWORD

    source = "".join(
        str(values[key])
        for key in sorted(values.keys())
    )

    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def verify_tbank_notification(data):
    if not isinstance(data, dict):
        return False

    received_token = data.get("Token")

    if not received_token:
        return False

    try:
        expected_token = tbank_token(data)
        return hmac.compare_digest(
            str(received_token).lower(),
            expected_token.lower(),
        )
    except Exception as exc:
        print("T-Bank signature verification error:", repr(exc))
        return False


# =========================================================
# CREATE T-BANK PAYMENT
# =========================================================

def create_tbank_payment(order_id, amount):
    if not TBANK_TERMINAL_KEY:
        raise RuntimeError("TBANK_TERMINAL_KEY is not configured")

    if not TBANK_PASSWORD:
        raise RuntimeError("TBANK_PASSWORD is not configured")

    amount_decimal = Decimal(str(amount))

    amount_kopecks = int(
        (amount_decimal * 100).quantize(
            Decimal("1"),
            rounding=ROUND_HALF_UP,
        )
    )

    if amount_kopecks <= 0:
        raise ValueError("Payment amount must be greater than zero")

    payload = {
        "TerminalKey": TBANK_TERMINAL_KEY,
        "Amount": amount_kopecks,
        "OrderId": str(order_id),
        "Description": f"Оплата заказа AGFLOWERS №{order_id}",
        "PayType": "O",
        "Language": "ru",
        "NotificationURL": TBANK_NOTIFICATION_URL,
        "SuccessURL": TBANK_SUCCESS_URL,
        "FailURL": TBANK_FAIL_URL,
    }

    payload["Token"] = tbank_token(payload)

    headers = {
        "Content-Type": "application/json",
    }

    # If a Bearer API Token is configured, send it as well.
    if TBANK_API_TOKEN:
        headers["Authorization"] = f"Bearer {TBANK_API_TOKEN}"

    response = requests.post(
        TBANK_API_URL,
        json=payload,
        headers=headers,
        timeout=30,
    )

    response.raise_for_status()

    result = response.json()

    if result.get("Success") is not True:
        raise RuntimeError(
            "T-Bank payment initialization failed: "
            + str(result.get("Message") or result.get("Details") or result)
        )

    payment_url = result.get("PaymentURL")
    payment_id = result.get("PaymentId")

    if not payment_url or not payment_id:
        raise RuntimeError(
            "T-Bank response does not contain PaymentURL or PaymentId"
        )

    return {
        "payment_id": str(payment_id),
        "payment_url": payment_url,
        "status": str(result.get("Status") or "NEW"),
    }


# =========================================================
# HELPER FUNCTIONS
# =========================================================

def allowed_file(filename):
    return (
        bool(filename)
        and "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS
    )


def save_uploaded_file(file):
    if not file or not file.filename:
        return ""

    if not allowed_file(file.filename):
        return ""

    safe_name = secure_filename(file.filename)

    if "." not in safe_name:
        return ""

    extension = safe_name.rsplit(".", 1)[1].lower()
    filename = f"{uuid.uuid4().hex}.{extension}"

    file.save(os.path.join(UPLOAD_FOLDER, filename))

    return f"/static/uploads/{filename}"


def delete_uploaded_file(image_path):
    if not image_path or not image_path.startswith("/static/uploads/"):
        return

    filename = os.path.basename(image_path)
    filepath = os.path.join(UPLOAD_FOLDER, filename)

    try:
        if os.path.isfile(filepath):
            os.remove(filepath)
    except OSError as exc:
        print("Image deletion error:", exc)


@app.template_filter("from_json")
def from_json(value):
    try:
        return json.loads(value or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        return []


def admin_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if "admin_id" not in session:
            return redirect(url_for("admin_login"))
        return view(*args, **kwargs)
    return wrapped_view


def render_admin_error(message, endpoint="admin_products"):
    flash(message, "error")
    return redirect(url_for(endpoint))


def payment_page(title, message):
    html = f"""
    <!DOCTYPE html>
    <html lang="ru">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>{title} | AGFLOWERS</title>
        <style>
            body {{
                margin: 0;
                padding: 24px;
                min-height: 100vh;
                box-sizing: border-box;
                display: flex;
                align-items: center;
                justify-content: center;
                background: #fff7fb;
                color: #333;
                font-family: Arial, sans-serif;
                text-align: center;
            }}
            .card {{
                max-width: 480px;
                width: 100%;
                padding: 35px 25px;
                box-sizing: border-box;
                background: white;
                border-radius: 22px;
                box-shadow: 0 10px 40px rgba(0,0,0,.07);
            }}
            h1 {{ color: #36bdb4; }}
            p {{ line-height: 1.6; }}
            a {{
                display: inline-block;
                margin-top: 18px;
                padding: 13px 24px;
                color: white;
                background: #36bdb4;
                border-radius: 12px;
                text-decoration: none;
            }}
        </style>
    </head>
    <body>
        <div class="card">
            <h1>{title}</h1>
            <p>{message}</p>
            <a href="/">Вернуться в магазин</a>
        </div>
    </body>
    </html>
    """

    response = make_response(html)
    response.mimetype = "text/html"
    return response


# =========================================================
# HOME PAGE
# =========================================================

@app.route("/")
def home():
    conn = get_db()
    try:
        products = conn.execute("""
            SELECT *
            FROM products
            WHERE available = 1
            ORDER BY id
        """).fetchall()
    finally:
        conn.close()

    return render_template("index.html", products=products)


@app.route("/robots.txt")
def robots_txt():
    response = make_response("User-agent: *\nAllow: /\n")
    response.mimetype = "text/plain"
    return response


# =========================================================
# CREATE ORDER AND PAYMENT
# =========================================================

@app.route("/send-order", methods=["POST"])
def send_order():
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "success": False,
            "error": "Не удалось получить данные заказа.",
        }), 400

    name = str(data.get("name", "")).strip()
    phone = str(data.get("phone", "")).strip()
    address = str(data.get("address", "")).strip()
    items = data.get("items")

    if not name or not phone or not address:
        return jsonify({
            "success": False,
            "error": "Заполните имя, телефон и адрес.",
        }), 400

    if len(name) > 150 or len(phone) > 50 or len(address) > 1000:
        return jsonify({
            "success": False,
            "error": "Проверьте длину введённых данных.",
        }), 400

    if not isinstance(items, list) or not items or len(items) > 50:
        return jsonify({
            "success": False,
            "error": "Корзина пуста или содержит слишком много позиций.",
        }), 400

    quantities = {}

    for item in items:
        if not isinstance(item, dict):
            return jsonify({
                "success": False,
                "error": "Некорректные данные товара.",
            }), 400

        try:
            product_id = int(item.get("id"))
            quantity = int(item.get("quantity"))
        except (ValueError, TypeError, OverflowError):
            return jsonify({
                "success": False,
                "error": "Некорректный товар в корзине.",
            }), 400

        if product_id <= 0 or quantity < 1 or quantity > 100:
            return jsonify({
                "success": False,
                "error": "Некорректное количество товара.",
            }), 400

        quantities[product_id] = quantities.get(product_id, 0) + quantity

        if quantities[product_id] > 100:
            return jsonify({
                "success": False,
                "error": "Слишком большое количество одного товара.",
            }), 400

    product_ids = list(quantities.keys())
    conn = None

    try:
        conn = get_db()

        products = conn.execute("""
            SELECT id, name, price
            FROM products
            WHERE id = ANY(%s)
              AND available = 1
        """, (product_ids,)).fetchall()

        products_by_id = {
            int(product["id"]): product
            for product in products
        }

        if len(products_by_id) != len(product_ids):
            return jsonify({
                "success": False,
                "error": "Один из товаров больше недоступен. Обновите страницу и попробуйте снова.",
            }), 400

        total = Decimal("0.00")
        clean_items = []

        for product_id, quantity in quantities.items():
            product = products_by_id[product_id]
            price = Decimal(str(product["price"]))

            if not price.is_finite() or price < 0:
                raise ValueError("Invalid product price in database.")

            line_total = price * quantity
            total += line_total

            clean_items.append({
                "id": product_id,
                "name": product["name"],
                "quantity": quantity,
                "price": float(price),
            })

        if total <= 0:
            return jsonify({
                "success": False,
                "error": "Сумма заказа должна быть больше нуля.",
            }), 400

        result = conn.execute("""
            INSERT INTO orders
            (name, phone, address, items, total, status, payment_status)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (
            name,
            phone,
            address,
            json.dumps(clean_items, ensure_ascii=False),
            total,
            "Новый",
            "CREATING",
        )).fetchone()

        order_id = result["id"]
        conn.commit()

    except Exception as exc:
        if conn:
            conn.rollback()

        print("Order save error:", repr(exc))

        return jsonify({
            "success": False,
            "error": "Не удалось сохранить заказ. Попробуйте позже.",
        }), 500

    finally:
        if conn:
            conn.close()

    # Create payment after saving the order
    try:
        payment = create_tbank_payment(order_id, total)

        conn = get_db()
        try:
            conn.execute("""
                UPDATE orders
                SET payment_id = %s,
                    payment_url = %s,
                    payment_status = %s
                WHERE id = %s
            """, (
                payment["payment_id"],
                payment["payment_url"],
                payment["status"],
                order_id,
            ))
            conn.commit()
        finally:
            conn.close()

    except Exception as exc:
        print("T-Bank payment creation error:", repr(exc))

        conn = get_db()
        try:
            conn.execute("""
                UPDATE orders
                SET payment_status = 'FAILED'
                WHERE id = %s
            """, (order_id,))
            conn.commit()
        finally:
            conn.close()

        return jsonify({
            "success": False,
            "order_id": order_id,
            "error": (
                "Заказ сохранён, но не удалось создать ссылку на оплату. "
                "Попробуйте оформить заказ позже или свяжитесь с магазином."
            ),
        }), 502

    # Telegram notification about the new unpaid order
    order_text = (
        f"🌸 НОВЫЙ ЗАКАЗ №{order_id}\n"
        f"⏳ ОЖИДАЕТ ОПЛАТЫ\n\n"
        f"👤 Имя: {name}\n"
        f"📞 Телефон: {phone}\n"
        f"📍 Адрес: {address}\n\n"
        "🛍 Товары:\n"
    )

    for item in clean_items:
        order_text += (
            f"• {item['name']} — {item['quantity']} шт. × "
            f"{item['price']:g} ₽\n"
        )

    order_text += f"\n💰 Итого: {total:g} ₽"

    telegram_sent = (
        send_telegram_message(order_text) == len(TELEGRAM_CHAT_IDS)
    )

    return jsonify({
        "success": True,
        "order_id": order_id,
        "payment_url": payment["payment_url"],
        "telegram_sent": telegram_sent,
        "message": "Заказ создан. Перенаправляем на оплату.",
    })


# =========================================================
# T-BANK NOTIFICATION
# =========================================================

@app.route("/tbank/notification", methods=["POST"])
def tbank_notification():
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        data = request.form.to_dict()

    if not isinstance(data, dict) or not data:
        return "Invalid notification", 400

    if not verify_tbank_notification(data):
        print("T-Bank notification: invalid signature")
        return "Invalid signature", 403

    terminal_key = str(data.get("TerminalKey", ""))
    if terminal_key != str(TBANK_TERMINAL_KEY or ""):
        print("T-Bank notification: wrong terminal")
        return "Wrong terminal", 403

    payment_id = str(data.get("PaymentId", ""))
    order_id = str(data.get("OrderId", ""))
    status = str(data.get("Status", ""))
    success = data.get("Success")

    if not payment_id or not order_id:
        return "Missing payment information", 400

    conn = get_db()

    try:
        order = conn.execute("""
            SELECT id, total, payment_id, payment_status
            FROM orders
            WHERE id = %s
            FOR UPDATE
        """, (order_id,)).fetchone()

        if not order:
            conn.rollback()
            return "Order not found", 404

        if str(order["payment_id"] or "") != payment_id:
            conn.rollback()
            return "Payment does not match order", 400

        try:
            expected_amount = int(
                (
                    Decimal(str(order["total"])) * 100
                ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )
            received_amount = int(data.get("Amount"))
        except (ValueError, TypeError, InvalidOperation):
            conn.rollback()
            return "Invalid amount", 400

        if expected_amount != received_amount:
            conn.rollback()
            return "Amount mismatch", 400

        # Only a verified successful CONFIRMED notification marks paid.
        if success is True and status == "CONFIRMED":
            already_paid = order["payment_status"] == "CONFIRMED"

            conn.execute("""
                UPDATE orders
                SET payment_status = 'CONFIRMED',
                    paid_at = COALESCE(paid_at, CURRENT_TIMESTAMP)
                WHERE id = %s
            """, (order_id,))

            conn.commit()

            if not already_paid:
                message = (
                    f"✅ ОПЛАТА ПОДТВЕРЖДЕНА!\n\n"
                    f"🌸 Заказ №{order_id}\n"
                    f"💰 Сумма: {Decimal(str(order['total'])):g} ₽\n"
                    f"💳 Payment ID: {payment_id}"
                )
                send_telegram_message(message)

        else:
            # Do not overwrite a previously confirmed payment.
            if order["payment_status"] != "CONFIRMED":
                conn.execute("""
                    UPDATE orders
                    SET payment_status = %s
                    WHERE id = %s
                """, (status or "UNKNOWN", order_id))
                conn.commit()
            else:
                conn.commit()

    except Exception as exc:
        conn.rollback()
        print("T-Bank notification processing error:", repr(exc))
        return "Processing error", 500

    finally:
        conn.close()

    return "OK", 200


# =========================================================
# PAYMENT RETURN PAGES
# These pages do not confirm payment.
# Only the verified bank notification does that.
# =========================================================

@app.route("/payment/success")
def payment_success():
    return payment_page(
        "Спасибо за заказ!",
        "Банк вернул вас после оплаты. Мы проверяем поступление платежа. "
        "Подтверждение оплаты появится после получения уведомления от Т-Банка.",
    )


@app.route("/payment/fail")
def payment_fail():
    return payment_page(
        "Оплата не завершена",
        "Платёж не был завершён. Если деньги были списаны, "
        "дождитесь проверки банка и свяжитесь с магазином.",
    )


# =========================================================
# ADMIN LOGIN
# =========================================================

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if not username or not password:
            return render_template(
                "admin_login.html",
                error="Заполни логин и пароль.",
            )

        conn = get_db()
        try:
            admin = conn.execute("""
                SELECT *
                FROM admins
                WHERE username = %s
            """, (username,)).fetchone()
        finally:
            conn.close()

        if admin and check_password_hash(admin["password_hash"], password):
            session.clear()
            session["admin_id"] = admin["id"]
            session["admin_username"] = admin["username"]
            session.permanent = True
            return redirect(url_for("admin_panel"))

        return render_template(
            "admin_login.html",
            error="Неверный логин или пароль.",
        )

    return render_template("admin_login.html")


@app.route("/admin/logout")
def admin_logout():
    session.clear()
    return redirect(url_for("admin_login"))


# =========================================================
# ADMIN DASHBOARD AND STATISTICS
# =========================================================

@app.route("/admin")
@admin_required
def admin_panel():
    conn = get_db()

    try:
        orders_count = conn.execute(
            "SELECT COUNT(*) AS count FROM orders"
        ).fetchone()["count"]

        products_count = conn.execute(
            "SELECT COUNT(*) AS count FROM products"
        ).fetchone()["count"]

        admins_count = conn.execute(
            "SELECT COUNT(*) AS count FROM admins"
        ).fetchone()["count"]

        new_orders_count = conn.execute("""
            SELECT COUNT(*) AS count
            FROM orders
            WHERE status = 'Новый'
        """).fetchone()["count"]

        today_orders = conn.execute("""
            SELECT COUNT(*) AS count
            FROM orders
            WHERE created_at::date = CURRENT_DATE
        """).fetchone()["count"]

        today_revenue = conn.execute("""
            SELECT COALESCE(SUM(total), 0) AS total
            FROM orders
            WHERE created_at::date = CURRENT_DATE
              AND COALESCE(status, '') <> 'Отменён'
              AND (
                  payment_status = 'CONFIRMED'
                  OR payment_status IS NULL
              )
        """).fetchone()["total"]

        month_orders = conn.execute("""
            SELECT COUNT(*) AS count
            FROM orders
            WHERE date_trunc('month', created_at)
                = date_trunc('month', CURRENT_TIMESTAMP)
        """).fetchone()["count"]

        month_revenue = conn.execute("""
            SELECT COALESCE(SUM(total), 0) AS total
            FROM orders
            WHERE date_trunc('month', created_at)
                = date_trunc('month', CURRENT_TIMESTAMP)
              AND COALESCE(status, '') <> 'Отменён'
              AND (
                  payment_status = 'CONFIRMED'
                  OR payment_status IS NULL
              )
        """).fetchone()["total"]

        revenue = conn.execute("""
            SELECT
                COALESCE(SUM(total), 0) AS total,
                COUNT(*) AS count
            FROM orders
            WHERE COALESCE(status, '') <> 'Отменён'
              AND (
                  payment_status = 'CONFIRMED'
                  OR payment_status IS NULL
              )
        """).fetchone()

        total_revenue = revenue["total"]
        average_check = (
            total_revenue / revenue["count"]
            if revenue["count"] else 0
        )

    finally:
        conn.close()

    return render_template(
        "admin.html",
        orders_count=orders_count,
        products_count=products_count,
        admins_count=admins_count,
        new_orders_count=new_orders_count,
        today_orders=today_orders,
        today_revenue=today_revenue,
        month_orders=month_orders,
        month_revenue=month_revenue,
        total_revenue=total_revenue,
        average_check=average_check,
    )


# =========================================================
# ORDERS
# =========================================================

@app.route("/admin/orders")
@admin_required
def admin_orders():
    conn = get_db()
    try:
        orders = conn.execute("""
            SELECT *
            FROM orders
            ORDER BY id DESC
        """).fetchall()
    finally:
        conn.close()

    return render_template("admin_orders.html", orders=orders)


@app.route("/admin/order/<int:order_id>/status", methods=["POST"])
@admin_required
def update_order_status(order_id):
    allowed_statuses = [
        "Новый", "В обработке", "Готов",
        "Доставляется", "Выполнен", "Отменён",
    ]

    status = request.form.get("status", "Новый")

    if status not in allowed_statuses:
        status = "Новый"

    conn = get_db()
    try:
        conn.execute("""
            UPDATE orders
            SET status = %s
            WHERE id = %s
        """, (status, order_id))
        conn.commit()
    finally:
        conn.close()

    return redirect(url_for("admin_orders"))


# =========================================================
# PRODUCTS
# =========================================================

@app.route("/admin/products")
@admin_required
def admin_products():
    conn = get_db()
    try:
        products = conn.execute("""
            SELECT *
            FROM products
            ORDER BY id
        """).fetchall()
    finally:
        conn.close()

    return render_template("admin_products.html", products=products)


# =========================================================
# ADD PRODUCT
# =========================================================

@app.route("/admin/products/add", methods=["POST"])
@admin_required
def add_product():
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    emoji = request.form.get("emoji", "🌸").strip() or "🌸"

    try:
        price = Decimal(
            request.form.get("price", "0").replace(",", ".")
        )
        if not price.is_finite() or price < 0:
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        return render_admin_error("Укажи корректную цену.")

    if not name:
        return render_admin_error("Укажи название товара.")

    available = 1 if request.form.get("available") == "on" else 0

    image = ""
    uploaded_file = request.files.get("image")

    if uploaded_file and uploaded_file.filename:
        image = save_uploaded_file(uploaded_file)
        if not image:
            return render_admin_error(
                "Формат фото должен быть JPG, JPEG, PNG или WEBP."
            )

    conn = get_db()
    try:
        conn.execute("""
            INSERT INTO products
            (name, description, price, image, emoji, available)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (name, description, price, image, emoji, available))
        conn.commit()
    finally:
        conn.close()

    flash("Товар успешно добавлен!", "success")
    return redirect(url_for("admin_products"))


# =========================================================
# EDIT PRODUCT
# =========================================================

@app.route("/admin/products/<int:product_id>/edit", methods=["GET", "POST"])
@admin_required
def edit_product(product_id):
    conn = get_db()

    try:
        product = conn.execute("""
            SELECT *
            FROM products
            WHERE id = %s
        """, (product_id,)).fetchone()

        if not product:
            flash("Товар не найден.", "error")
            return redirect(url_for("admin_products"))

        if request.method == "POST":
            name = request.form.get("name", "").strip()
            description = request.form.get("description", "").strip()
            emoji = request.form.get("emoji", "🌸").strip() or "🌸"

            try:
                price = Decimal(
                    request.form.get("price", "0").replace(",", ".")
                )
                if not price.is_finite() or price < 0:
                    raise InvalidOperation
            except (InvalidOperation, ValueError):
                flash("Укажи корректную цену.", "error")
                return redirect(url_for("edit_product", product_id=product_id))

            if not name:
                flash("Укажи название товара.", "error")
                return redirect(url_for("edit_product", product_id=product_id))

            available = 1 if request.form.get("available") == "on" else 0
            image = product["image"] or ""

            if request.form.get("remove_image") == "on":
                delete_uploaded_file(image)
                image = ""

            uploaded_file = request.files.get("image")

            if uploaded_file and uploaded_file.filename:
                new_image = save_uploaded_file(uploaded_file)

                if not new_image:
                    flash(
                        "Формат фото должен быть JPG, JPEG, PNG или WEBP.",
                        "error",
                    )
                    return redirect(url_for("edit_product", product_id=product_id))

                delete_uploaded_file(image)
                image = new_image

            conn.execute("""
                UPDATE products
                SET name = %s,
                    description = %s,
                    price = %s,
                    image = %s,
                    emoji = %s,
                    available = %s
                WHERE id = %s
            """, (
                name, description, price,
                image, emoji, available, product_id,
            ))
            conn.commit()

            flash("Товар успешно изменён!", "success")
            return redirect(url_for("admin_products"))

    finally:
        conn.close()

    return render_template("admin_edit_product.html", product=product)


# =========================================================
# DELETE PRODUCT
# =========================================================

@app.route("/admin/products/<int:product_id>/delete", methods=["POST"])
@admin_required
def delete_product(product_id):
    conn = get_db()

    try:
        product = conn.execute("""
            SELECT image
            FROM products
            WHERE id = %s
        """, (product_id,)).fetchone()

        if product:
            conn.execute(
                "DELETE FROM products WHERE id = %s",
                (product_id,),
            )
            conn.commit()
            delete_uploaded_file(product["image"])
    finally:
        conn.close()

    flash("Товар удалён.", "success")
    return redirect(url_for("admin_products"))


# =========================================================
# ADMINISTRATORS
# =========================================================

@app.route("/admin/admins")
@admin_required
def admin_admins():
    conn = get_db()
    try:
        admins = conn.execute("""
            SELECT id, username
            FROM admins
            ORDER BY id
        """).fetchall()
    finally:
        conn.close()

    return render_template("admin_admins.html", admins=admins)


@app.route("/admin/add-admin", methods=["POST"])
@admin_required
def add_admin():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")

    if not username or not password:
        return render_admin_error("Заполни логин и пароль.", "admin_admins")

    conn = get_db()

    try:
        conn.execute("""
            INSERT INTO admins (username, password_hash)
            VALUES (%s, %s)
        """, (username, generate_password_hash(password)))
        conn.commit()

    except UniqueViolation:
        conn.rollback()
        return render_admin_error("Такой логин уже существует.", "admin_admins")

    finally:
        conn.close()

    flash("Администратор добавлен.", "success")
    return redirect(url_for("admin_admins"))


@app.route("/admin/delete-admin/<int:admin_id>", methods=["POST"])
@admin_required
def delete_admin(admin_id):
    if admin_id == session.get("admin_id"):
        return render_admin_error(
            "Нельзя удалить текущий аккаунт.",
            "admin_admins",
        )

    conn = get_db()
    try:
        conn.execute(
            "DELETE FROM admins WHERE id = %s",
            (admin_id,),
        )
        conn.commit()
    finally:
        conn.close()

    flash("Администратор удалён.", "success")
    return redirect(url_for("admin_admins"))


# =========================================================
# ERRORS AND HEALTH CHECK
# =========================================================

@app.errorhandler(413)
def too_large(error):
    flash(
        "Фотография слишком большая. Максимальный размер — 8 МБ.",
        "error",
    )
    return redirect(url_for("admin_products"))


@app.route("/health")
def health():
    conn = None

    try:
        conn = get_db()
        conn.execute("SELECT 1")
        return jsonify({
            "status": "ok",
            "database": "connected",
        })
    except Exception as exc:
        print("Health check error:", repr(exc))
        return jsonify({
            "status": "error",
            "database": "unavailable",
        }), 500
    finally:
        if conn:
            conn.close()


# =========================================================
# STARTUP
# =========================================================

init_db()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000)),
        debug=False,
    )
