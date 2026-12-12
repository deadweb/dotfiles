#!/usr/bin/env python3
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


def load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        raise FileNotFoundError(f"Не знайдено .env файл: {env_path}")
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        os.environ.setdefault(key, val)


def parse_account_map(raw_map: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for item in raw_map.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" not in item:
            raise ValueError(f"Некоректний елемент ACCOUNT_MAP: {item}")
        mono_id, ff_id = item.split(":", 1)
        pairs.append((mono_id.strip(), ff_id.strip()))
    return pairs


def parse_keywords(raw_kw: str) -> list[str]:
    return [part.strip().lower() for part in raw_kw.split(",") if part.strip()]


def parse_history_since(raw_since: str, tz: ZoneInfo) -> int | None:
    raw_since = raw_since.strip()
    if not raw_since:
        return None
    dt = datetime.strptime(raw_since, "%Y-%m-%d").replace(tzinfo=tz)
    return int(dt.timestamp())


def fmt_ts(ts: int, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(int(ts), tz=tz).strftime("%Y-%m-%d %H:%M:%S %Z")


def notify(title: str, message: str, enabled: bool = True) -> None:
    print(f"[НОТИФІКАЦІЯ] {title}: {message}")
    if not enabled:
        return
    notify_send = shutil.which("notify-send")
    if not notify_send:
        return

    env = os.environ.copy()
    env.setdefault("DISPLAY", ":0")
    uid = os.getuid()
    bus_path = Path(f"/run/user/{uid}/bus")
    if "DBUS_SESSION_BUS_ADDRESS" not in env and bus_path.exists():
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"

    try:
        subprocess.run(
            [notify_send, "-a", "Firefly Mono Sync", title, message],
            env=env,
            check=False,
            timeout=5,
        )
    except Exception:
        pass


def http_json(
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict | None = None,
    timeout: int = 90,
) -> tuple[int, dict | list]:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        return exc.code, {"error": err_body}
    except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
        return 0, {"error": f"Network/timeout error: {exc}"}


def http_json_retry(
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict | None = None,
    timeout: int = 120,
    retries: int = 3,
    backoff_sec: float = 3.0,
) -> tuple[int, dict | list]:
    last_status = 0
    last_resp: dict | list = {"error": "Unknown error"}

    for attempt in range(1, retries + 1):
        status, resp = http_json(
            url=url,
            method=method,
            headers=headers,
            payload=payload,
            timeout=timeout,
        )
        last_status, last_resp = status, resp

        retryable = status == 0 or status == 429 or status >= 500
        if not retryable or attempt == retries:
            return status, resp

        sleep_for = backoff_sec * attempt
        print(
            f"Повторна спроба ({attempt}/{retries}) через {sleep_for:.1f} с для {method} {url} (HTTP {status})...",
            file=sys.stderr,
        )
        time.sleep(sleep_for)

    return last_status, last_resp


def load_state(state_path: Path) -> dict:
    if state_path.exists():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {"accounts": {}}


def save_state(state_path: Path, state: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(state_path)


def currency_code_to_iso(code: int) -> str:
    mapping = {
        980: "UAH",
        840: "USD",
        978: "EUR",
    }
    if code not in mapping:
        raise ValueError(f"Невідомий числовий код валюти Monobank: {code}")
    return mapping[code]


def should_skip_transfer(
    tx: dict,
    keywords: list[str],
    skip_directions: set[str],
) -> bool:
    if not keywords or not skip_directions:
        return False

    tx_type = "withdrawal" if int(tx.get("amount", 0)) < 0 else "deposit"
    if "both" not in skip_directions and tx_type not in skip_directions:
        return False

    haystack = f"{tx.get('description', '')} {tx.get('comment', '')}".lower()
    return any(kw in haystack for kw in keywords)


def build_firefly_payload(tx: dict, ff_account_id: str, apply_rules: bool = False) -> dict:
    amount_abs = round(abs(tx["amount"]) / 100.0, 2)
    is_withdrawal = tx["amount"] < 0
    tx_type = "withdrawal" if is_withdrawal else "deposit"
    dt_iso = datetime.fromtimestamp(tx["time"], tz=timezone.utc).isoformat()

    desc_parts = [tx.get("description", "").strip()]
    if tx.get("comment"):
        desc_parts.append(f"({tx['comment'].strip()})")
    description = " ".join(p for p in desc_parts if p) or f"Mono tx {tx['id']}"

    notes_lines = [f"Monobank ID: {tx['id']}"]
    if "mcc" in tx:
        notes_lines.append(f"MCC: {tx['mcc']}")
    if "operationAmount" in tx and tx.get("currencyCode") != 980:
        notes_lines.append(f"Operation amount (minor): {tx['operationAmount']}")

    split: dict = {
        "type": tx_type,
        "date": dt_iso,
        "amount": f"{amount_abs:.2f}",
        "description": description[:255],
        "currency_code": currency_code_to_iso(int(tx["currencyCode"])),
        "external_id": str(tx["id"]),
        "notes": "\n".join(notes_lines),
    }

    if is_withdrawal:
        split["source_id"] = ff_account_id
    else:
        split["destination_id"] = ff_account_id

    return {
        "error_if_duplicate_hash": True,
        "apply_rules": apply_rules,
        "fire_webhooks": False,
        "transactions": [split],
    }


def build_older_windows(
    acc_state: dict,
    recent_start_ts: int,
    history_since_ts: int | None,
    chunk_sec: int,
) -> list[tuple[int, int]]:
    upper_ts = acc_state.get("older_cursor_ts")
    cur_end = int(upper_ts) if upper_ts is not None else recent_start_ts
    lower_limit = int(history_since_ts) if history_since_ts is not None else 0

    if cur_end <= lower_limit:
        return []

    windows: list[tuple[int, int]] = []
    while cur_end > lower_limit:
        cur_start = max(cur_end - chunk_sec, lower_limit)
        windows.append((cur_start, cur_end))
        cur_end = cur_start
    return windows


def process_window(
    mono_id: str,
    ff_id: str,
    from_ts: int,
    to_ts: int,
    mono_headers: dict[str, str],
    ff_headers: dict[str, str],
    ff_url: str,
    tz: ZoneInfo,
    imported_set: set[str],
    failed_set: set[str],
    transfer_keywords: list[str],
    skip_directions: set[str],
    apply_rules: bool,
    is_older_backfill: bool,
    ff_timeout: int = 120,
) -> tuple[str, int, int]:
    from_str = fmt_ts(from_ts, tz)
    to_str = fmt_ts(to_ts, tz)
    stmt_url = (
        f"https://api.monobank.ua/personal/statement/"
        f"{urllib.parse.quote(mono_id)}/{from_ts}/{to_ts}"
    )
    print(f"[{mono_id} -> FF#{ff_id}] Запит виписки з {from_str} до {to_str}...")

    status, statement = http_json_retry(
        stmt_url,
        method="GET",
        headers=mono_headers,
        timeout=30,
        retries=2,
        backoff_sec=5.0,
    )
    if status != 200 or not isinstance(statement, list):
        err_text = json.dumps(statement, ensure_ascii=False)
        if is_older_backfill and status == 400 and "out of bounds" in err_text.lower():
            print(f"[{mono_id} -> FF#{ff_id}] Даних глибше {to_str} немає.")
            return "exhausted", 0, 0
        print(f"Помилка отримання виписки для {mono_id} (HTTP {status}): {err_text}", file=sys.stderr)
        return "error", 0, 0

    if is_older_backfill and len(statement) == 0:
        print(f"[{mono_id} -> FF#{ff_id}] Даних за {from_str}..{to_str} немає.")
        return "exhausted", 0, 0

    created_count = 0
    skipped_count = 0
    had_tx_error = False

    for tx in reversed(statement):
        tx_id = str(tx.get("id", ""))
        if not tx_id or tx_id in imported_set:
            skipped_count += 1
            continue

        if tx_id in failed_set:
            skipped_count += 1
            continue

        if should_skip_transfer(tx, transfer_keywords, skip_directions):
            imported_set.add(tx_id)
            skipped_count += 1
            continue

        payload = build_firefly_payload(tx, ff_id, apply_rules=apply_rules)
        tx_status, tx_resp = http_json_retry(
            f"{ff_url}/api/v1/transactions",
            method="POST",
            headers=ff_headers,
            payload=payload,
            timeout=ff_timeout,
            retries=3,
            backoff_sec=3.0,
        )
        if 200 <= tx_status < 300:
            imported_set.add(tx_id)
            created_count += 1
        else:
            msg = json.dumps(tx_resp, ensure_ascii=False)
            msg_low = msg.lower()
            if "duplicate" in msg_low or "hash" in msg_low:
                imported_set.add(tx_id)
                skipped_count += 1
            elif "200032" in msg_low or "cannot find transaction" in msg_low:
                imported_set.add(tx_id)
                skipped_count += 1
                print(
                    f"Пропущено транзакцію {tx_id} (HTTP {tx_status}, код 200032 — дубль/видалено правилом): {msg}",
                    file=sys.stderr,
                )
            else:
                failed_set.add(tx_id)
                had_tx_error = True
                print(f"Помилка створення транзакції {tx_id} (HTTP {tx_status}): {msg}", file=sys.stderr)

    print(
        f"[{mono_id} -> FF#{ff_id}] Вікно {from_str}..{to_str}: "
        f"імпортовано {created_count}, пропущено {skipped_count}"
    )
    return ("error" if had_tx_error else "ok"), created_count, skipped_count


def main() -> int:
    base_dir = Path(__file__).resolve().parent
    load_dotenv(base_dir / ".env")

    mono_token = os.environ.get("MONO_TOKEN", "").strip()
    ff_url = os.environ.get("FIREFLY_URL", "http://127.0.0.1:8080").strip().rstrip("/")
    ff_token = os.environ.get("FIREFLY_TOKEN", "").strip()
    ff_timeout = max(int(os.environ.get("FIREFLY_TIMEOUT", "120")), 30)
    tz_name = os.environ.get("TZ", "Europe/Kyiv").strip()
    tz = ZoneInfo(tz_name)
    history_since_ts = parse_history_since(os.environ.get("HISTORY_SINCE", ""), tz)
    recent_days = min(max(int(os.environ.get("RECENT_DAYS", "30")), 1), 31)
    recent_sec = recent_days * 86400
    chunk_days = min(max(int(os.environ.get("CHUNK_DAYS", "30")), 1), 31)
    chunk_sec = chunk_days * 86400
    pause_sec = max(int(os.environ.get("REQUEST_PAUSE_SEC", "65")), 60)
    account_map_raw = os.environ.get("ACCOUNT_MAP", "").strip()
    state_file = Path(os.environ.get("STATE_FILE", str(base_dir / "state.json")))
    apply_rules = os.environ.get("APPLY_RULES", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    notify_enabled = os.environ.get("NOTIFY_ENABLED", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    transfer_keywords = parse_keywords(os.environ.get("SKIP_TRANSFER_KEYWORDS", ""))
    skip_directions = {
        part.strip().lower()
        for part in os.environ.get("SKIP_TRANSFER_DIRECTIONS", "deposit").split(",")
        if part.strip()
    }

    if not mono_token or not ff_token or not account_map_raw:
        err_msg = "Перевір MONO_TOKEN, FIREFLY_TOKEN та ACCOUNT_MAP у .env"
        print(f"Помилка: {err_msg}", file=sys.stderr)
        notify("Помилка синхронізації", "Не вдалось імпортувати дані: перевір конфігурацію .env.", enabled=notify_enabled)
        return 1

    pairs = parse_account_map(account_map_raw)
    state = load_state(state_file)
    now_ts = int(time.time())
    recent_start_ts = now_ts - recent_sec

    mono_headers = {"X-Token": mono_token}
    ff_headers = {
        "Authorization": f"Bearer {ff_token}",
        "Accept": "application/vnd.api+json",
    }

    made_request = False
    total_created = 0
    total_skipped = 0
    has_errors = False

    def wait_rate_limit() -> None:
        nonlocal made_request
        if made_request:
            print(f"Пауза {pause_sec} с для дотримання ліміту API Monobank...")
            time.sleep(pause_sec)
        made_request = True

    try:
        print("=== Крок 1: Синхронізація всіх рахунків за останні 30 днів ===")
        for mono_id, ff_id in pairs:
            acc_state = state["accounts"].setdefault(
                mono_id,
                {
                    "older_history_done": False,
                    "older_cursor_ts": None,
                    "last_ts": None,
                    "imported_ids": [],
                    "failed_ids": [],
                },
            )
            imported_set = set(acc_state.get("imported_ids", []))
            failed_set = set(acc_state.get("failed_ids", []))

            wait_rate_limit()
            win_status, created, skipped = process_window(
                mono_id=mono_id,
                ff_id=ff_id,
                from_ts=recent_start_ts,
                to_ts=now_ts,
                mono_headers=mono_headers,
                ff_headers=ff_headers,
                ff_url=ff_url,
                tz=tz,
                imported_set=imported_set,
                failed_set=failed_set,
                transfer_keywords=transfer_keywords,
                skip_directions=skip_directions,
                apply_rules=apply_rules,
                is_older_backfill=False,
                ff_timeout=ff_timeout,
            )

            total_created += created
            total_skipped += skipped
            acc_state["last_ts"] = max(int(acc_state.get("last_ts") or 0), now_ts)
            if acc_state.get("older_cursor_ts") is None:
                acc_state["older_cursor_ts"] = recent_start_ts
            acc_state["imported_ids"] = sorted(imported_set)[-5000:]
            acc_state["failed_ids"] = sorted(failed_set)[-1000:]
            save_state(state_file, state)

            if win_status == "error":
                has_errors = True

        print("=== Крок 2: Дозавантаження давніших даних (старше 30 днів) ===")
        for mono_id, ff_id in pairs:
            acc_state = state["accounts"].setdefault(
                mono_id,
                {
                    "older_history_done": False,
                    "older_cursor_ts": recent_start_ts,
                    "last_ts": now_ts,
                    "imported_ids": [],
                    "failed_ids": [],
                },
            )

            if bool(acc_state.get("older_history_done", False)):
                print(f"[{mono_id} -> FF#{ff_id}] Давніші дані вже забрано раніше, пропускаємо.")
                continue

            imported_set = set(acc_state.get("imported_ids", []))
            failed_set = set(acc_state.get("failed_ids", []))
            windows = build_older_windows(
                acc_state=acc_state,
                recent_start_ts=recent_start_ts,
                history_since_ts=history_since_ts,
                chunk_sec=chunk_sec,
            )

            if not windows:
                acc_state["older_history_done"] = True
                save_state(state_file, state)
                print(f"[{mono_id} -> FF#{ff_id}] Давніших даних немає. Все синхронізовано.")
                continue

            for from_ts, to_ts in windows:
                wait_rate_limit()
                win_status, created, skipped = process_window(
                    mono_id=mono_id,
                    ff_id=ff_id,
                    from_ts=from_ts,
                    to_ts=to_ts,
                    mono_headers=mono_headers,
                    ff_headers=ff_headers,
                    ff_url=ff_url,
                    tz=tz,
                    imported_set=imported_set,
                    failed_set=failed_set,
                    transfer_keywords=transfer_keywords,
                    skip_directions=skip_directions,
                    apply_rules=apply_rules,
                    is_older_backfill=True,
                    ff_timeout=ff_timeout,
                )

                total_created += created
                total_skipped += skipped
                acc_state["imported_ids"] = sorted(imported_set)[-5000:]
                acc_state["failed_ids"] = sorted(failed_set)[-1000:]

                if win_status == "ok":
                    acc_state["older_cursor_ts"] = from_ts
                    save_state(state_file, state)
                elif win_status == "exhausted":
                    acc_state["older_cursor_ts"] = from_ts
                    acc_state["older_history_done"] = True
                    save_state(state_file, state)
                    print(f"[{mono_id} -> FF#{ff_id}] Давніших даних немає. Все синхронізовано.")
                    break
                else:
                    has_errors = True
                    save_state(state_file, state)
                    break

            if not has_errors and not bool(acc_state.get("older_history_done", False)):
                acc_state["older_history_done"] = True
                save_state(state_file, state)
                print(f"[{mono_id} -> FF#{ff_id}] Давніших даних немає. Все синхронізовано.")

    except KeyboardInterrupt:
        save_state(state_file, state)
        print("\nРоботу було зупинено користувачем. Прогрес збережено у state.json.")
        notify(
            "Firefly Mono Sync",
            "Не вдалось імпортувати дані: роботу було зупинено. Прогрес збережено.",
            enabled=notify_enabled,
        )
        return 130

    if has_errors:
        notify(
            "Firefly Mono Sync",
            "Не вдалось імпортувати дані: виникли помилки під час синхронізації.",
            enabled=notify_enabled,
        )
        return 1

    notify(
        "Firefly Mono Sync",
        f"Імпортовано транзакцій: {total_created}",
        enabled=notify_enabled,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
