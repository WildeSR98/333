#!/usr/bin/env python3
"""mailfarm — массовое создание ящиков на mail.tm + чтение писем-подтверждений.

Команды:
  python mailfarm.py domains                  доступные домены mail.tm
  python mailfarm.py create 200               создать 200 ящиков (дозапись в mailboxes.csv)
  python mailfarm.py check                    показать письма во всех ящиках
  python mailfarm.py check a@b.com --wait 120 ждать письмо в одном ящике до 120 сек
  python mailfarm.py confirm a@b.com          вывести ссылки-подтверждения из писем
  python mailfarm.py confirm a@b.com --open   ...и открыть их в браузере

Учёт ведётся в mailboxes.csv рядом со скриптом:
  email, password, created, status (created -> mail -> confirmed)
"""

import argparse
import csv
import random
import re
import string
import sys
import time
import webbrowser
from pathlib import Path

import requests

API = "https://api.mail.tm"
GM_API = "https://api.guerrillamail.com/ajax.php"
GM_DOMAINS = ("guerrillamailblock.com", "grr.la", "sharklasers.com",
              "guerrillamail.net", "guerrillamail.org", "guerrillamail.de",
              "guerrillamailbiz.com", "spam4.me", "pokemail.net")
CSV_PATH = Path(__file__).with_name("mailboxes.csv")
FIELDS = ["email", "password", "created", "status"]
URL_RE = re.compile(r'https?://[^\s<>"\')\]]+')


def collection(data):
    """mail.tm отдаёт либо список, либо hydra-коллекцию — приводим к списку."""
    if isinstance(data, list):
        return data
    return data.get("hydra:member", [])


def api(method, path, token=None, **kw):
    headers = {
        "User-Agent": "mailfarm/1.0",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for attempt in range(6):
        r = requests.request(method, API + path, headers=headers, timeout=20, **kw)
        if r.status_code == 429:  # rate limit — ждём и повторяем
            wait = 2**attempt + random.random()
            print(f"  [rate limit] пауза {wait:.0f} с ...")
            time.sleep(wait)
            continue
        return r
    return r


def rand_local(prefix="user"):
    return prefix + "".join(random.choices(string.ascii_lowercase + string.digits, k=8))


def rand_password():
    chars = string.ascii_letters + string.digits
    return "".join(random.choices(chars, k=14)) + "!" + random.choice(string.ascii_uppercase)


def load_rows():
    if not CSV_PATH.exists():
        return []
    with open(CSV_PATH, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def save_rows(rows):
    with open(CSV_PATH, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)


def set_status(rows, email, status):
    for row in rows:
        if row["email"] == email:
            row["status"] = status
    save_rows(rows)


def gm_get(params):
    r = requests.get(GM_API, params=params,
                     headers={"User-Agent": "mailfarm/1.0"}, timeout=20)
    r.raise_for_status()
    return r.json()


def create_guerrilla_mailbox():
    """Ящик Guerrilla Mail: пароля нет, доступ по sid_token (gm:...)."""
    d = gm_get({"f": "get_email_address", "lang": "en"})
    address, sid = d.get("email_addr"), d.get("sid_token")
    if not address or not sid:
        raise RuntimeError(f"guerrillamail: неожиданный ответ {str(d)[:120]}")
    return address, "gm:" + sid


def get_token(email, password):
    if password.startswith("gm:"):
        return password  # guerrilla-сессия живёт в sid_token
    r = api("POST", "/token", json={"address": email, "password": password})
    if r.status_code != 200:
        raise RuntimeError(f"не удалось войти в {email}: {r.status_code} {r.text[:200]}")
    return r.json()["token"]


_mailtm_cooldown = 0.0  # до этого момента mail.tm не пробуем после сбоя


def create_mailbox(prefix="user"):
    """Создать один ящик: сначала mail.tm, при сбое — Guerrilla Mail
    (после сбоя mail.tm отключается на 30 минут)."""
    global _mailtm_cooldown
    if time.time() >= _mailtm_cooldown:
        try:
            domains = [d["domain"] for d in collection(api("GET", "/domains").json()) if d.get("isActive")]
            for _ in range(3):
                address = f"{rand_local(prefix)}@{random.choice(domains)}"
                password = rand_password()
                r = api("POST", "/accounts", json={"address": address, "password": password})
                if r.status_code == 201:
                    return address, password
                time.sleep(1)
            raise RuntimeError("mail.tm: ящик не создался за 3 попытки")
        except Exception as e:
            _mailtm_cooldown = time.time() + 1800
            print(f"  [mail.tm недоступен: {str(e)[:70]} -> Guerrilla Mail, кулдаун 30 мин]")
            return create_guerrilla_mailbox()
    return create_guerrilla_mailbox()


def message_links(token, msg_id):
    """Все уникальные ссылки из письма (text + html)."""
    if token.startswith("gm:"):
        d = gm_get({"f": "fetch_email", "email_id": str(msg_id), "sid_token": token[3:]})
        text = d.get("mail_body") or ""
    else:
        r = api("GET", f"/messages/{msg_id}", token=token)
        body = r.json()
        text = body.get("text") or ""
        for chunk in body.get("html") or []:
            text += "\n" + chunk
    links = [u.rstrip(".,;") for u in URL_RE.findall(text)]
    return list(dict.fromkeys(links))


def iter_messages(token):
    if token.startswith("gm:"):
        d = gm_get({"f": "get_email_list", "offset": 0, "sid_token": token[3:]})
        return [{"id": m["mail_id"],
                 "from": {"address": m.get("mail_from", "?")},
                 "subject": m.get("mail_subject", "")}
                for m in d.get("list", [])]
    r = api("GET", "/messages?page=1", token=token)
    return collection(r.json())


def cmd_domains(_):
    for d in collection(api("GET", "/domains").json()):
        if d.get("isActive"):
            print(d["domain"])


def cmd_create(args):
    domains = [d["domain"] for d in collection(api("GET", "/domains").json()) if d.get("isActive")]
    if not domains:
        sys.exit("нет активных доменов mail.tm")
    rows = load_rows()
    made = 0
    while made < args.count:
        address = f"{rand_local(args.prefix)}@{random.choice(domains)}"
        password = rand_password()
        r = api("POST", "/accounts", json={"address": address, "password": password})
        if r.status_code == 201:
            rows.append({
                "email": address,
                "password": password,
                "created": time.strftime("%Y-%m-%d %H:%M:%S"),
                "status": "created",
            })
            made += 1
            print(f"[{made}/{args.count}] {address}")
            save_rows(rows)
        elif r.status_code == 422:  # адрес занят — просто пробуем другой
            continue
        else:
            print(f"  ошибка создания {address}: {r.status_code} {r.text[:200]}")
            time.sleep(3)
        time.sleep(args.delay)
    print(f"\nГотово: {made} ящиков, учёт в {CSV_PATH.name}")


def cmd_check(args):
    rows = load_rows()
    if not rows:
        sys.exit(f"{CSV_PATH.name} пуст — сначала create")
    if args.email:
        rows = [row for row in rows if row["email"] == args.email]
        if not rows:
            sys.exit("email не найден в CSV")
    for row in rows:
        email = row["email"]
        try:
            token = get_token(email, row["password"])
        except RuntimeError as e:
            print(f"\n{email}: {e}")
            continue
        deadline = time.time() + args.wait if args.wait else 0
        while True:
            msgs = iter_messages(token)
            if msgs or not deadline or time.time() > deadline:
                break
            time.sleep(5)
        print(f"\n=== {email} — писем: {len(msgs)}")
        for m in msgs:
            print(f"  [{m['createdAt'][:16]}] {m.get('subject', '')} (от {m['from'].get('address', '?')})")
            for link in message_links(token, m["id"]):
                print(f"    {link}")
        if msgs and row["status"] == "created":
            set_status(load_rows(), email, "mail")


def cmd_confirm(args):
    rows = load_rows()
    row = next((r for r in rows if r["email"] == args.email), None)
    if not row:
        sys.exit("email не найден в CSV")
    token = get_token(args.email, row["password"])
    msgs = iter_messages(token)
    if not msgs:
        sys.exit("письм нет — запустите check --wait после регистрации")
    links = []
    for m in msgs:
        links.extend(message_links(token, m["id"]))
    if not links:
        sys.exit("в письмах не найдено ни одной ссылки")
    print("Ссылки-подтверждения:")
    for link in links:
        print(f"  {link}")
        if args.open:
            webbrowser.open(link)
    set_status(load_rows(), args.email, "confirmed")


def main():
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("domains").set_defaults(func=cmd_domains)

    c = sub.add_parser("create")
    c.add_argument("count", type=int)
    c.add_argument("--prefix", default="user", help="начало имени ящика (по умолчанию user)")
    c.add_argument("--delay", type=float, default=1.5, help="пауза между созданием, сек")
    c.set_defaults(func=cmd_create)

    k = sub.add_parser("check")
    k.add_argument("email", nargs="?")
    k.add_argument("--wait", type=int, default=0, help="ждать письмо до N секунд (для одного email)")
    k.set_defaults(func=cmd_check)

    f = sub.add_parser("confirm")
    f.add_argument("email")
    f.add_argument("--open", action="store_true", help="открыть ссылки в браузере")
    f.set_defaults(func=cmd_confirm)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
