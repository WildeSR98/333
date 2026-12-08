#!/usr/bin/env python3
"""wsr_reg — регистрация аккаунтов wsr1..wsrN на loe-game.com (сервер NewAge [x2]).

Полный цикл на каждый аккаунт: создать ящик mail.tm -> POST регистрации ->
дождаться письма -> перейти по ссылке активации. Учёт в accounts.csv,
повторный запуск продолжает с места остановки и «долечивает» незавершённые.

Команды:
  python wsr_reg.py run 1 200              основной прогон
  python wsr_reg.py run 1 200 --delay 20   медленнее (рекомендуется, если режут)
  python wsr_reg.py run 1 200 --proxy http://user:pass@host:port
  python wsr_reg.py finish                 дозабрать письма/активации для незавершённых
  python wsr_reg.py status                 сводка по accounts.csv

Важно: логин в игре = ПРЕФИКС + wsrN (префикс выдаёт панель, пишется в game_login).
"""

import argparse
import csv
import random
import re
import string
import sys
import time
from pathlib import Path

import requests

import mailfarm as mf

SITE = "https://loe-game.com"
SIGNUP_URL = f"{SITE}/ru/sign-up"
SIGNIN_URL = f"{SITE}/ru/sign-in"
INPUT_URL = f"{SITE}/input"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
CSRF_RE = re.compile(r'csrf-token"\s+content="([a-f0-9]+)"')
PREFIX_RE = re.compile(r'<option value="([A-Z]{2,4}_)" selected')
CODE_LINK_RE = re.compile(r'https?://[^\s"\'<>]*sign-up/code/[^\s"\'<>]+')

CSV_PATH = Path(__file__).with_name("accounts.csv")
FIELDS = ["n", "login", "game_login", "email", "mail_password",
          "game_password", "logged_in", "sid", "status", "note", "registered_at"]
# status: done | reg (зарегистрирован, ждёт активации) | fail_post | fail_letter


def gen_game_password():
    alphabet = string.ascii_letters + string.digits
    pwd = random.choices(string.ascii_lowercase, k=6) + random.choices(string.digits, k=4) \
        + random.choices(string.ascii_uppercase, k=2)
    random.shuffle(pwd)
    return "".join(pwd) + "!"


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


def signup_session(proxy=None):
    """Свежая сессия: куки + CSRF + актуальный префикс логина."""
    s = requests.Session()
    s.headers["User-Agent"] = UA
    if proxy:
        s.proxies.update({"http": proxy, "https": proxy})
    r = s.get(SIGNUP_URL, timeout=30)
    csrf = CSRF_RE.search(r.text)
    prefix = PREFIX_RE.search(r.text)
    if not csrf or not prefix:
        raise RuntimeError(f"не удалось распарсить страницу (csrf={bool(csrf)}, prefix={bool(prefix)})")
    return s, csrf.group(1), prefix.group(1)


def post_signup(s, csrf, prefix, login, email, password, sid):
    data = {
        "module_form": r"Modules\Globals\SignUp\SignUp",
        "module": "signup",
        "type_reg": "#r-email",
        "sid": sid,
        "prefix": prefix,
        "login": login,
        "email": email,
        "password": password,
        "terms": "on",
        "subscribe": "on",
    }
    r = s.post(INPUT_URL, data=data, timeout=30, headers={
        "X-CSRF-TOKEN": csrf,
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json",
    })
    try:
        return r.json()
    except ValueError:
        return {"status": "danger", "text": f"не-JSON ответ: HTTP {r.status_code}"}


def signin_session(proxy=None):
    """Свежая сессия для входа (куки + CSRF)."""
    s = requests.Session()
    s.headers["User-Agent"] = UA
    if proxy:
        s.proxies.update({"http": proxy, "https": proxy})
    r = s.get(SIGNIN_URL, timeout=30)
    csrf = CSRF_RE.search(r.text)
    if not csrf:
        raise RuntimeError("не удалось распарсить CSRF на странице входа")
    return s, csrf.group(1)


def post_signin(s, csrf, email, password, sid):
    data = {
        "module_form": r"Modules\Globals\SignIn\SignIn",
        "module": "signin",
        "type_login": "email",
        "sid": sid,
        "email": email,
        "password": password,
        "remember-me": "on",
    }
    r = s.post(INPUT_URL, data=data, timeout=30, headers={
        "X-CSRF-TOKEN": csrf,
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json",
    })
    try:
        return r.json()
    except ValueError:
        return {"status": "danger", "text": f"не-JSON ответ: HTTP {r.status_code}"}


def login_account(row, args, tries=8):
    """Вход в мастер-аккаунт, с ожиданием при рейт-лимите панели.
    Возвращает (ok, note)."""
    wait = 45
    for _ in range(tries):
        s, csrf = signin_session(args.proxy)
        resp = post_signin(s, csrf, row["email"], row["game_password"], args.sid)
        if resp.get("status") == "success":
            return True, ""
        text = resp.get("text", "?")
        if "обращений" in text:  # «Превышено количество обращений...»
            print(f"  рейт-лимит входа, жду {wait} с ...")
            time.sleep(wait)
            wait = min(wait * 2, 300)
            continue
        return False, text[:200]
    return False, "рейт-лимит входа: не пробилось за 8 попыток"


def login_account_smart(row, args, tries=8):
    """Как login_account, но если панель отвечает «Проверьте правильность ввода
    следующих полей!» — пробуем и другие известные sid (989/609): аккаунт мог
    быть создан на другом сервере. При успехе запоминает рабочий sid в row."""
    sids = [args.sid] + [x for x in ("989", "609") if x != args.sid]
    last_note = "?"
    for i in range(tries):
        sid = sids[i % len(sids)]
        s, csrf = signin_session(args.proxy)
        resp = post_signin(s, csrf, row["email"], row["game_password"], sid)
        if resp.get("status") == "success":
            row["sid"] = sid
            return True, ""
        text = resp.get("text", "?")
        last_note = text[:200]
        if "обращений" in text:
            print(f"  рейт-лимит входа, жду {min(45 * (2 ** i), 300)} с ...")
            time.sleep(min(45 * (2 ** i), 300))
            continue
        if "Проверьте правильность" in text and len(sids) > 1:
            print(f"  sid={sid} не подошёл, пробую другой сервер ...")
            time.sleep(2)
            continue
        return False, last_note
    return False, f"рейт-лимит/не удалось за {tries} попыток: {last_note}"


def cmd_login(args):
    rows = load_rows()
    pending = [r for r in rows if r["status"] == "done" and not r.get("logged_in")]
    if not pending:
        print("нет аккаунтов, ждущих первого входа")
        return
    print(f"первый вход нужен: {len(pending)} аккаунтам")
    for row in pending:
        print(f"[{row['login']}] вход ...")
        try:
            ok, note = login_account_smart(row, args)
        except Exception as e:
            ok, note = False, f"{type(e).__name__}: {e}"[:200]
        if ok:
            row["logged_in"] = time.strftime("%Y-%m-%d %H:%M:%S")
            row["note"] = ""
            print("  вошёл")
        else:
            row["note"] = f"login: {note}"
            print(f"  не вышло: {note}")
        save_rows(rows)
        time.sleep(args.login_delay + random.uniform(0, 2))


def wait_activation_link(email, mail_password, timeout):
    """Ждём письмо и возвращаем ссылку вида .../sign-up/code/XXXX."""
    token = mf.get_token(email, mail_password)
    deadline = time.time() + timeout
    while time.time() < deadline:
        for m in mf.iter_messages(token):
            for link in mf.message_links(token, m["id"]):
                if CODE_LINK_RE.fullmatch(link):
                    return link
        time.sleep(5)
    return None


def activate(link, proxy=None):
    proxies = {"http": proxy, "https": proxy} if proxy else None
    r = requests.get(link, timeout=30, allow_redirects=True,
                     headers={"User-Agent": UA}, proxies=proxies)
    return r.status_code == 200


def process_account(row, args):
    """Один аккаунт от начала до конца. Меняет row на месте."""
    email, mail_pwd = mf.create_mailbox(args.mail_prefix)
    row.update(email=email, mail_password=mail_pwd,
               game_password=gen_game_password(),
               registered_at=time.strftime("%Y-%m-%d %H:%M:%S"))

    s, csrf, prefix = signup_session(args.proxy)
    row["game_login"] = prefix + row["login"]
    resp = post_signup(s, csrf, prefix, row["login"], email, row["game_password"], args.sid)
    if resp.get("status") != "success":
        row["status"] = "fail_post"
        row["note"] = resp.get("text", "?")[:200]
        print(f"  регистрация отклонена: {row['note']}")
        return
    row["status"] = "reg"
    row["note"] = ""
    print(f"  зарегистрирован {row['game_login']} ({email}), жду письмо ...")

    link = wait_activation_link(email, mail_pwd, args.mail_wait)
    if not link:
        row["status"] = "fail_letter"
        row["note"] = f"письмо не пришло за {args.mail_wait} с"
        print("  письмо не пришло — потом можно догнать командой finish")
        return
    if activate(link, args.proxy):
        row["status"] = "done"
        print(f"  активирован -> {row['game_login']}")
        ok, note = login_account(row, args, tries=3)
        if ok:
            row["logged_in"] = time.strftime("%Y-%m-%d %H:%M:%S")
            row["note"] = ""
            print("  вход в мастер-аккаунт выполнен")
        else:
            row["note"] = f"login: {note}"
            print(f"  вход не вышел ({note}) — догонит команда login")
    else:
        row["status"] = "fail_letter"
        row["note"] = "ссылка активации вернула не-200"
        print("  активация не удалась — догоните командой finish")


def finish_account(row, args):
    """Дозабрать письмо/активацию для уже зарегистрированного аккаунта."""
    link = wait_activation_link(row["email"], row["mail_password"], args.mail_wait)
    if link and activate(link, args.proxy):
        row["status"] = "done"
        row["note"] = ""
        print(f"  активирован -> {row['game_login']}")
        ok, note = login_account(row, args, tries=3)
        if ok:
            row["logged_in"] = time.strftime("%Y-%m-%d %H:%M:%S")
            print("  вход в мастер-аккаунт выполнен")
        else:
            row["note"] = f"login: {note}"
    else:
        print("  письмо/активация всё ещё не доступны")


def cmd_run(args):
    rows = load_rows()
    by_n = {int(r["n"]): r for r in rows}
    for n in range(args.n_from, args.n_to + 1):
        login = f"{args.login_prefix}{n}"
        row = by_n.get(n)
        if row and row["status"] == "done":
            print(f"[{login}] уже готов — пропуск")
            continue
        if not row:
            row = {f: "" for f in FIELDS}
            row.update(n=n, login=login, status="new")
            rows.append(row)
            by_n[n] = row
        row["login"] = login
        print(f"[{login}] ...")
        try:
            if row["status"] in ("reg", "fail_letter") and row["email"]:
                finish_account(row, args)
            elif row["status"] != "done":
                process_account(row, args)
        except Exception as e:
            row["note"] = f"{type(e).__name__}: {e}"[:200]
            if row["status"] not in ("done", "reg", "fail_post", "fail_letter"):
                row["status"] = "fail_post"
            print(f"  ошибка: {e}")
        save_rows(rows)
        if n < args.n_to:
            time.sleep(args.delay + random.uniform(0, 3))
    if getattr(args, "fix_after", False):
        print("\n=== run завершён, запускаю автодолечивание ===\n")
        cmd_fix(args)


def cmd_finish(args):
    rows = load_rows()
    pending = [r for r in rows
               if r["status"] in ("reg", "fail_letter")
               or (r["status"] == "fail_post" and r["email"])]
    if not pending:
        print("незавершённых нет")
        return
    print(f"незавершённых: {len(pending)}")
    for row in pending:
        print(f"[{row['login']}] ...")
        try:
            finish_account(row, args)
        except Exception as e:
            print(f"  ошибка: {e}")
        save_rows(rows)
        time.sleep(3)


def cmd_status(_):
    rows = load_rows()
    if not rows:
        print("accounts.csv пуст")
        return
    counts = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print(f"всего: {len(rows)}, первый вход сделан: {sum(1 for r in rows if r.get('logged_in'))}")
    for status, count in sorted(counts.items()):
        print(f"  {status}: {count}")
    for r in rows:
        if r["status"] != "done":
            print(f"  ! {r['login']}: {r['status']} {r['note'][:80]}")


def cmd_export(_):
    rows = load_rows()
    done = sorted((r for r in rows if r["status"] == "done"), key=lambda r: int(r["n"]))
    out = Path(__file__).with_name("game_logins.txt")
    with open(out, "w", encoding="utf-8") as f:
        for r in done:
            f.write(f"{r['game_login']} {r['game_password']}\n")
    print(f"{out.name}: {len(done)} аккаунтов (логин пароль — для входа в игру)")


def cmd_fix(args):
    """Автодолечивание всех проблемных аккаунтов: finish -> login -> export."""

    def pending_rows(rows):
        return [r for r in rows
                if r["status"] in ("reg", "fail_letter")
                or (r["status"] == "fail_post" and r["email"])
                or (r["status"] == "done" and not r.get("logged_in"))]

    for round_no in range(1, args.rounds + 1):
        rows = load_rows()
        pending = pending_rows(rows)
        if not pending:
            break
        print(f"=== Раунд {round_no}: проблемных {len(pending)} ===")

        # 1) дозабор писем/активаций
        for row in pending:
            if row["status"] in ("reg", "fail_letter") or (row["status"] == "fail_post" and row["email"]):
                print(f"[{row['login']}] finish ...")
                try:
                    finish_account(row, args)
                except Exception as e:
                    print(f"  ошибка: {e}")
                save_rows(rows)
                time.sleep(3)

        # 2) вход в те, что стали done без logged_in
        rows = load_rows()
        by_n = {int(r["n"]): r for r in rows}
        for row in list(pending):
            cur = by_n[int(row["n"])]
            if cur["status"] == "done" and not cur.get("logged_in"):
                print(f"[{cur['login']}] login ...")
                try:
                    ok, note = login_account_smart(cur, args)
                except Exception as e:
                    ok, note = False, f"{type(e).__name__}: {e}"[:200]
                if ok:
                    cur["logged_in"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    cur["note"] = ""
                    print("  вошёл")
                else:
                    cur["note"] = f"login: {note}"
                    print(f"  не вышло: {note}")
                save_rows(rows)
                time.sleep(args.login_delay + random.uniform(0, 2))

        # если после раунда ничего не изменилось — дальше крутить бессмысленно
        rows = load_rows()
        if not pending_rows(rows):
            break
        still = len(pending_rows(rows))
        print(f"после раунда {round_no} осталось проблемных: {still}")
        if round_no < args.rounds:
            print(f"жду {int(args.retry_wait)} с перед следующим раундом ...")
            time.sleep(args.retry_wait)

    cmd_export(None)
    print()
    cmd_status(None)


def main():
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--sid", default="609", help="id сервера (609=Spark x1, 989=NewAge x2)")
    common.add_argument("--delay", type=float, default=10, help="пауза между аккаунтами, сек")
    common.add_argument("--mail-wait", type=int, default=120, help="сколько секунд ждать письмо")
    common.add_argument("--mail-prefix", default="wsr", help="префикс ящиков mail.tm")
    common.add_argument("--proxy", default=None, help="http(s)-прокси для запросов к игре")
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", parents=[common])
    r.add_argument("n_from", type=int)
    r.add_argument("n_to", type=int)
    r.add_argument("--fix-after", action="store_true",
                   help="после прогона сразу запустить долечивание (finish -> login -> export)")
    r.add_argument("--rounds", type=int, default=3, help="(для --fix-after) число раундов")
    r.add_argument("--retry-wait", type=float, default=120,
                   help="(для --fix-after) пауза между раундами, сек")
    r.add_argument("--login-delay", type=float, default=8,
                   help="(для --fix-after) пауза между входами, сек")
    r.set_defaults(func=cmd_run, login_prefix="wsr")

    r = sub.add_parser("run2", parents=[common], help="(запасной) произвольный префикс логина")
    r.add_argument("login_prefix")
    r.add_argument("n_from", type=int)
    r.add_argument("n_to", type=int)
    r.set_defaults(func=cmd_run)

    sub.add_parser("finish", parents=[common]).set_defaults(func=cmd_finish)
    login_p = sub.add_parser("login", parents=[common])
    login_p.add_argument("--login-delay", type=float, default=8, help="пауза между входами, сек")
    login_p.set_defaults(func=cmd_login)

    fix_p = sub.add_parser("fix", parents=[common],
                           help="автодолечивание: finish -> login -> export (без ручных команд)")
    fix_p.add_argument("--login-delay", type=float, default=8, help="пауза между входами, сек")
    fix_p.add_argument("--rounds", type=int, default=3, help="сколько раундов долечивания сделать")
    fix_p.add_argument("--retry-wait", type=float, default=120,
                       help="пауза между раундами, сек (ждать создания мастер-аккаунтов)")
    fix_p.set_defaults(func=cmd_fix)

    sub.add_parser("status").set_defaults(func=cmd_status)
    sub.add_parser("export").set_defaults(func=cmd_export)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
