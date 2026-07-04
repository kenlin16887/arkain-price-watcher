#!/usr/bin/env python3
"""
Arkain Price Watcher — 淘寶/天貓商品價格監控

    用法:
        python price_watcher.py --login            # 首次: 登入淘寶並保存 cookies
        python price_watcher.py                    # 檢查所有商品 (headless, 使用已保存 cookies)
        python price_watcher.py --headless=false   # 可見模式 (debug, 不載入 cookies)
        python price_watcher.py --product=0        # 只檢查第 0 個商品
        python price_watcher.py --init-db          # 初始化 DB (不爬)

環境變數:
    SMTP_FROM, SMTP_TO, SMTP_USER, SMTP_PASS  — Gmail SMTP (選填)
    PRODUCTS_JSON                              — 商品列表路徑 (預設: products.json)

DB: price_history.db (SQLite)
"""

import argparse
import json
import logging
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from dataclasses import dataclass, asdict
from typing import Optional

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("price_watcher")

# ── Config ──────────────────────────────────────────────────────────────

PRODUCTS_PATH = os.getenv("PRODUCTS_JSON", "products.json")
DB_PATH = "price_history.db"

# 淘寶/天貓等中國站點建議使用中國時區
TZ = "Asia/Shanghai"

# Playwright 設定
VIEWPORT = {"width": 1280, "height": 800}
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)
TIMEOUT_NAV = 30000  # 導航 timeout (ms)
TIMEOUT_WAIT = 15000  # 元素等待 timeout (ms)

# Cookies 持久化 — 淘寶/天貓需要登入後的 session
COOKIES_PATH = "taobao_cookies.json"

# SMTP (選填，不設定則只記錄不發信)
SMTP_FROM = os.getenv("SMTP_FROM", "kenlin16887@gmail.com")
SMTP_TO = os.getenv("SMTP_TO", "kenlin16889@gmail.com")
SMTP_USER = os.getenv("SMTP_USER", "kenlin16887@gmail.com")
SMTP_PASS = os.getenv("SMTP_PASS", "")  # 預設空 = 不發信

# ── Data Models ──────────────────────────────────────────────────────────

@dataclass
class Product:
    name: str
    url: str
    platform: str = "tmall"
    selectors: Optional[dict] = None
    notes: str = ""

    @classmethod
    def from_dict(cls, d):
        return cls(
            name=d["name"],
            url=d["url"],
            platform=d.get("platform", "tmall"),
            selectors=d.get("selectors"),
            notes=d.get("notes", ""),
        )


@dataclass
class PriceRecord:
    product_name: str
    product_url: str
    price: float
    title: str
    currency: str
    checked_at: str  # ISO datetime


# ── Database ─────────────────────────────────────────────────────────────

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS price_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_name TEXT NOT NULL,
            product_url TEXT NOT NULL,
            price REAL NOT NULL,
            title TEXT,
            currency TEXT DEFAULT 'CNY',
            checked_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_product_time
        ON price_history(product_name, checked_at DESC)
    """)
    conn.commit()
    return conn


def save_price(conn, record: PriceRecord):
    conn.execute(
        "INSERT INTO price_history (product_name, product_url, price, title, currency, checked_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (record.product_name, record.product_url, record.price,
         record.title, record.currency, record.checked_at),
    )
    conn.commit()


def get_last_price(conn, product_name: str) -> Optional[PriceRecord]:
    cursor = conn.execute(
        "SELECT product_name, product_url, price, title, currency, checked_at "
        "FROM price_history "
        "WHERE product_name = ? "
        "ORDER BY checked_at DESC LIMIT 1",
        (product_name,),
    )
    row = cursor.fetchone()
    if row:
        return PriceRecord(*row)
    return None


def get_price_history(conn, product_name: str, limit: int = 10):
    cursor = conn.execute(
        "SELECT checked_at, price FROM price_history "
        "WHERE product_name = ? "
        "ORDER BY checked_at DESC LIMIT ?",
        (product_name, limit),
    )
    return cursor.fetchall()


# ── Email ────────────────────────────────────────────────────────────────

def send_email(product_name: str, old_price: float, new_price: float, url: str):
    """透過 Gmail SMTP 發送價格下降通知。"""
    if not SMTP_PASS:
        log.info("SMTP_PASS 未設定，跳過 email 通知")
        return

    try:
        import smtplib
        from email.message import EmailMessage

        drop_pct = ((old_price - new_price) / old_price) * 100
        subject = f"💰 價格下降！{product_name} 降至 ¥{new_price:.2f}"
        body = f"""
商品: {product_name}
舊價格: ¥{old_price:.2f}
新價格: ¥{new_price:.2f} (↓ {drop_pct:.1f}%)
連結: {url}

檢查時間: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}
        """.strip()

        msg = EmailMessage()
        msg.set_content(body)
        msg["Subject"] = subject
        msg["From"] = SMTP_FROM
        msg["To"] = SMTP_TO

        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg)

        log.info("✅ Email 通知已發送至 %s", SMTP_TO)
    except Exception as e:
        log.error("❌ Email 發送失敗: %s", e)


# ── Cookie Persistence ──────────────────────────────────────────────────

def load_saved_cookies(context) -> bool:
    """嘗試載入已保存的 cookies，成功回傳 True。"""
    if not os.path.exists(COOKIES_PATH):
        log.info("  未找到 cookies 檔案 (%s)，需要先執行 --login", COOKIES_PATH)
        return False
    try:
        with open(COOKIES_PATH, "r") as f:
            cookies = json.load(f)
        context.add_cookies(cookies)
        log.info("  ✅ 已載入 %d 個 cookies (from %s)", len(cookies), COOKIES_PATH)
        return True
    except Exception as e:
        log.warning("  ⚠️ 載入 cookies 失敗: %s", e)
        return False


def save_cookies_from_context(context):
    """將目前 browser context 的 cookies 存檔。"""
    try:
        cookies = context.cookies()
        with open(COOKIES_PATH, "w") as f:
            json.dump(cookies, f, indent=2, ensure_ascii=False)
        log.info("  ✅ 已保存 %d 個 cookies → %s", len(cookies), COOKIES_PATH)
        return True
    except Exception as e:
        log.warning("  ⚠️ 保存 cookies 失敗: %s", e)
        return False


def login_flow():
    """開啟瀏覽器讓用戶手動登入淘寶/天貓，登入後保存 cookies。"""
    from playwright.sync_api import sync_playwright

    print("\n" + "=" * 60)
    print("🔐 淘寶/天貓 登入流程")
    print("=" * 60)
    print("1. 瀏覽器將會開啟 (非 headless)")
    print("2. 請手動登入淘寶/天貓帳號")
    print("3. 登入成功後，回到此終端按 Enter 繼續")
    print("4. Cookies 會自動保存，後續即可 headless 執行")
    print("=" * 60)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        context = browser.new_context(
            viewport=VIEWPORT,
            user_agent=USER_AGENT,
            locale="zh-CN",
            timezone_id=TZ,
        )
        page = context.new_page()

        taobao_login = "https://login.taobao.com/"
        log.info("🌐 正在開啟登入頁面: %s", taobao_login)
        page.goto(taobao_login, wait_until="domcontentloaded", timeout=TIMEOUT_NAV)
        page.wait_for_timeout(2000)

        input("⏳ 請在瀏覽器中完成登入，完成後按 Enter 繼續...")

        # 導航到 tmall 確認 session 有效
        log.info("🔍 驗證登入狀態...")
        page.goto("https://www.tmall.com/", wait_until="domcontentloaded", timeout=TIMEOUT_NAV)
        page.wait_for_timeout(3000)

        if "login" in page.url.lower():
            log.warning("⚠️ 似乎仍未登入成功，cookies 可能不完整")
            proceed = input("還是要保存 cookies 嗎？(y/n): ").strip().lower()
            if proceed != "y":
                browser.close()
                print("❌ 已取消")
                return

        save_cookies_from_context(context)

        print("\n📋 已保存 cookies！")
        print("   後續執行 `python price_watcher.py` 會自動載入 cookies。")
        print("   若 cookies 過期，重新執行 `python price_watcher.py --login` 即可。")

        browser.close()


# ── Price Extraction — Playwright ──────────────────────────────────────

def extract_price_from_page(page, product: Product) -> Optional[float]:
    """
    使用 Playwright page 物件提取價格。
    嘗試多種 CSS selector 與 heuristic。
    """
    selectors = product.selectors or {}
    price_selectors = selectors.get("price", ".tm-price, .price, [class*='price']")
    # 拆分逗號分隔的多個 selector
    sel_list = [s.strip() for s in price_selectors.split(",") if s.strip()]

    # 1) 逐一嘗試 CSS selector — 取第一個非零價格
    for sel in sel_list:
        try:
            # 收集所有匹配元素，跳過 0 元 / 免費
            els = page.query_selector_all(sel)
            for el in els:
                text = el.inner_text()
                parsed = parse_price(text)
                if parsed is not None and parsed > 0:
                    log.info("  提取價格: selector='%s' → ¥%.2f", sel, parsed)
                    return parsed
        except Exception:
            continue

    # 2) Fallback: 整個頁面 regex 掃描
    try:
        body_text = page.inner_text("body")
        prices = re.findall(r"¥\s*([0-9,]+\.\d{2})", body_text)
        if prices:
            val = float(prices[0].replace(",", ""))
            log.info("  提取價格: regex fallback → ¥%.2f", val)
            return val
    except Exception:
        pass

    # 3) Fallback: JavaScript eval 提取
    try:
        val = page.evaluate("""
            () => {
                const el = document.querySelector('.tm-price') ||
                           document.querySelector('.price') ||
                           document.querySelector('[class*="price"]');
                return el ? el.innerText.trim() : null;
            }
        """)
        if val:
            parsed = parse_price(val)
            if parsed is not None:
                log.info("  提取價格: JS eval → ¥%.2f", parsed)
                return parsed
    except Exception:
        pass

    return None


def parse_price(text: str) -> Optional[float]:
    """從文字中解析出價格數值。"""
    if not text:
        return None
    text = text.strip().replace(",", "")
    # 優先匹配 ¥1980、￥1980、HKD 1234.56、HK$1234.56 等格式
    # 整數價格 (¥1980) 和小數價格 (¥1980.00) 都支援
    m = re.search(r"(?:¥|￥|HKD|HK\$|price|價格|優惠|优惠)?\s*([0-9]+(?:\.[0-9]{1,2})?)", text, re.IGNORECASE)
    if m:
        return float(m.group(1))
    # 純數字嘗試
    m = re.search(r"^[0-9]+(?:\.[0-9]{1,2})?$", text)
    if m:
        return float(m.group(0))
    return None


def extract_title_from_page(page, product: Product) -> Optional[str]:
    """提取商品標題。"""
    selectors = product.selectors or {}
    title_sel = selectors.get("title", ".tb-main-title, .title, [class*='title'], h1")

    # 多 selector 嘗試
    for sel in [s.strip() for s in title_sel.split(",") if s.strip()]:
        try:
            el = page.wait_for_selector(sel, timeout=3000)
            if el:
                text = el.get_attribute("title") or el.inner_text()
                if text and len(text.strip()) > 3:
                    return text.strip()
        except Exception:
            continue
    return None


# ── Main Pipeline ────────────────────────────────────────────────────────

def check_product(conn, page, product: Product, dry_run: bool = False):
    """檢查單一商品的價格。"""
    log.info("🔍 檢查: %s (%s)", product.name, product.platform)

    try:
        # 導航到商品頁面
        resp = page.goto(product.url, wait_until="domcontentloaded", timeout=TIMEOUT_NAV)
        if resp and resp.status >= 400:
            log.warning("  ⚠️ HTTP %d — 可能被導向登入頁", resp.status)

        # 等待頁面穩定
        page.wait_for_timeout(3000)

        # 擷取當前 URL (偵測 redirect)
        current_url = page.url
        if "login" in current_url.lower() or "passport" in current_url.lower():
            log.warning("  ⚠️ 被導向登入頁面，需要 cookies/session")
            return None

        # 提取價格
        price = extract_price_from_page(page, product)
        title = extract_title_from_page(page, product)

        if price is None:
            log.warning("  ❌ 無法提取價格")
            return None

        if title:
            log.info("  商品: %s", title[:60])
        log.info("  價格: ¥%.2f", price)

        if dry_run:
            return price

        # 儲存到 DB
        now = datetime.now(timezone.utc).isoformat()
        record = PriceRecord(
            product_name=product.name,
            product_url=product.url,
            price=price,
            title=title or product.name,
            currency="CNY",
            checked_at=now,
        )
        save_price(conn, record)

        # 比對上次價格
        last = get_last_price(conn, product.name)
        if last and last.checked_at != now:
            diff = price - last.price
            log.info("  上次: ¥%.2f (變動: %+.2f)", last.price, diff)
            if diff < 0:
                log.info("  🎉 降價了！省 ¥%.2f", abs(diff))
                send_email(product.name, last.price, price, product.url)
            elif diff > 0:
                log.info("  📈 漲價 ¥%.2f", diff)
            else:
                log.info("  ➡️ 價格不變")

        return price

    except Exception as e:
        log.error("  ❌ 檢查失敗: %s", e)
        return None


def load_products(path: str) -> list[Product]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return [Product.from_dict(d) for d in data]


def run_batch(products: list[Product], headless: bool = True, product_idx: Optional[int] = None):
    """批次檢查所有商品。"""
    from playwright.sync_api import sync_playwright

    conn = init_db()

    if product_idx is not None:
        products = [products[product_idx]]

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        context = browser.new_context(
            viewport=VIEWPORT,
            user_agent=USER_AGENT,
            locale="zh-CN",
            timezone_id=TZ,
            permissions=[],
        )

        # 嘗試載入已保存的 cookies
        if headless:
            load_saved_cookies(context)

        page = context.new_page()

        results = []
        for i, product in enumerate(products):
            log.info("── [%d/%d] ──", i + 1, len(products))
            price = check_product(conn, page, product)
            results.append((product.name, price))
            # 商品之間等待，避免被 ban
            if i < len(products) - 1:
                time.sleep(3)

        browser.close()

    conn.close()
    return results


# ── CLI ──────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Arkain Price Watcher")
    parser.add_argument("--headless", default="true", choices=["true", "false"],
                        help="是否使用 headless 模式")
    parser.add_argument("--product", type=int, default=None,
                        help="只檢查指定索引的商品 (預設: 全部)")
    parser.add_argument("--login", action="store_true",
                        help="開啟瀏覽器手動登入淘寶/天貓並保存 cookies")
    parser.add_argument("--init-db", action="store_true",
                        help="只初始化 DB，不執行爬蟲")
    parser.add_argument("--products", default=PRODUCTS_PATH,
                        help=f"商品 JSON 路徑 (預設: {PRODUCTS_PATH})")
    parser.add_argument("--history", type=str, default=None,
                        help="查看指定商品名稱的歷史價格")
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="DEBUG 模式")
    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    # 建立 DB
    conn = init_db()
    conn.close()

    if args.login:
        login_flow()
        return

    if args.init_db:
        log.info("✅ DB 已初始化: %s", DB_PATH)
        return

    if args.history:
        conn = init_db()
        rows = get_price_history(conn, args.history, limit=20)
        if rows:
            print(f"\n📊 {args.history} 價格歷史:")
            print(f"{'時間':<25} {'價格':>10}")
            print("-" * 35)
            for ts, price in rows:
                print(f"{ts:<25} ¥{price:>8.2f}")
        else:
            print(f"沒有 {args.history} 的價格記錄")
        conn.close()
        return

    # 載入商品
    if not os.path.exists(args.products):
        log.error("❌ 找不到商品列表: %s", args.products)
        log.info("請先建立 %s (可參考 products.json 範本)", args.products)
        sys.exit(1)

    products = load_products(args.products)
    log.info("📦 共 %d 個商品", len(products))

    headless = args.headless.lower() == "true"
    results = run_batch(products, headless=headless, product_idx=args.product)

    # 總結
    print("\n" + "=" * 50)
    print("📋 本次檢查結果")
    print("=" * 50)
    success = 0
    for name, price in results:
        if price is not None:
            print(f"  ✅ {name}: ¥{price:.2f}")
            success += 1
        else:
            print(f"  ❌ {name}: 失敗")
    print(f"\n{success}/{len(results)} 成功")
    print(f"DB: {DB_PATH} ({os.path.getsize(DB_PATH)} bytes)" if os.path.exists(DB_PATH) else "")


if __name__ == "__main__":
    main()
