from datetime import datetime
import json
import os
from pathlib import Path
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from .config import MAX_PRICE_USD, STATE_FILE
from .travelpayouts import fetch_latest_tlv_prices
from .formatter import format_deal_post, resolve_language
from .telegram_sender import (
    edit_channel_post,
    send_channel_message,
    send_channel_photo,
)


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _resolve_state_file(lang: str) -> str:
    explicit = (os.environ.get("STATE_FILE") or "").strip()
    if explicit:
        return explicit

    base = (STATE_FILE or "data/posted_deals.json").strip()
    if lang == "he":
        path = Path(base)
        if "he" not in path.stem.lower():
            return str(path.with_name(f"{path.stem}_he{path.suffix}"))
    return base


def _get_timezone() -> ZoneInfo:
    tz_name = (os.environ.get("DEAL_TIMEZONE") or "Asia/Jerusalem").strip()
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("Asia/Jerusalem")


def _parse_iso_date(raw_value: str | None, tz: ZoneInfo) -> datetime | None:
    if not raw_value:
        return None
    text = str(raw_value).strip()
    if not text:
        return None

    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
        if len(text) == 10:
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                pass

    normalized = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is not None:
            dt = dt.astimezone(tz)
        return dt.replace(tzinfo=None)
    except ValueError:
        pass

    prefix = text[:10]
    if len(prefix) == 10:
        try:
            return datetime.strptime(prefix, "%Y-%m-%d")
        except ValueError:
            pass

    return None


def _has_valid_departure_date(flight: dict, today_date, tz: ZoneInfo) -> bool:
    dep_dt = _parse_iso_date(flight.get("departure_at"), tz)
    if dep_dt is None:
        return False
    return dep_dt.date() >= today_date


def load_state(path_str: str) -> dict:
    path = Path(path_str)
    if not path.exists():
        return {"posted": {}}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {"posted": {}}
    data = json.loads(raw)
    if not isinstance(data, dict):
        return {"posted": {}}
    data.setdefault("posted", {})
    return data


def save_state(path_str: str, state: dict) -> None:
    path = Path(path_str)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(path)


def make_route_key(flight: dict, lang: str = "ru") -> str:
    return "|".join([
        resolve_language(lang),
        str(flight.get("origin", "")).strip().upper(),
        str(flight.get("destination", "")).strip().upper(),
        str(flight.get("departure_at", ""))[:10],
        str(flight.get("return_at", ""))[:10],
    ])


def make_legacy_deal_key(flight: dict, lang: str = "ru") -> str:
    return "|".join([
        resolve_language(lang),
        str(flight.get("origin", "")).strip().upper(),
        str(flight.get("destination", "")).strip().upper(),
        str(flight.get("departure_at", ""))[:10],
        str(flight.get("return_at", ""))[:10],
        str(flight.get("value", "")).strip(),
    ])


def _find_existing_entry(
    posted: dict,
    flight: dict,
    lang: str,
) -> tuple[str | None, dict | None]:
    route_key = make_route_key(flight, lang=lang)
    if route_key in posted and isinstance(posted[route_key], dict):
        return route_key, posted[route_key]

    legacy_key = make_legacy_deal_key(flight, lang=lang)
    if legacy_key in posted and isinstance(posted[legacy_key], dict):
        return legacy_key, posted[legacy_key]

    unscoped_legacy = make_legacy_deal_key(flight, lang="")
    if unscoped_legacy in posted and isinstance(posted[unscoped_legacy], dict):
        return unscoped_legacy, posted[unscoped_legacy]

    prefix = f"{route_key}|"
    for existing_key, entry in posted.items():
        if existing_key.startswith(prefix) and isinstance(entry, dict):
            return existing_key, entry

    return None, None


def _has_deal_changed(entry: dict, price_val: float, flight: dict, rendered_text: str) -> bool:
    prev_text = entry.get("text")
    if prev_text is not None:
        return prev_text != rendered_text

    try:
        prev_price = float(entry.get("price"))
        if abs(prev_price - price_val) > 1e-6:
            return True
    except (TypeError, ValueError):
        return True

    prev_airline = str(entry.get("airline") or "").strip().upper()
    curr_airline = str(flight.get("airline") or "").strip().upper()
    if prev_airline != curr_airline:
        return True

    try:
        prev_transfers = int(entry.get("transfers", 0))
        curr_transfers = int(flight.get("number_of_changes") or 0)
        if prev_transfers != curr_transfers:
            return True
    except (TypeError, ValueError):
        pass

    return False


def run() -> None:
    lang = resolve_language()
    max_price = _env_float("MAX_PRICE_USD", float(MAX_PRICE_USD))
    max_posts = max(1, _env_int("MAX_POSTS_PER_RUN", 5))
    send_delay = max(0.0, _env_float("SEND_DELAY_SECONDS", 2.5))
    state_path = _resolve_state_file(lang)

    disable_preview = _env_flag("DISABLE_LINK_PREVIEW", default=True)
    send_photo = _env_flag("SEND_CITY_PHOTO", default=True)
    update_in_place = _env_flag("UPDATE_IN_PLACE", default=True)
    force_republish = _env_flag("FORCE_REPUBLISH", default=False)
    dry_run = _env_flag("DRY_RUN", default=False)

    tz = _get_timezone()
    today_date = datetime.now(tz).date()

    state = load_state(state_path)
    posted = state.setdefault("posted", {})
    flights = fetch_latest_tlv_prices(limit=100, max_date_lookups=15)

    fetched_count = len(flights)
    skipped_no_date = 0
    skipped_price = 0
    skipped_dup = 0
    skipped_city = 0
    skipped_cap = 0
    new_count = 0
    updated_count = 0
    sample_prices: list[float] = []
    candidates: list[tuple[float, str, dict, str | None, dict | None]] = []

    for flight in flights:
        if not _has_valid_departure_date(flight, today_date, tz):
            skipped_no_date += 1
            continue

        price = flight.get("value")
        if price is None:
            skipped_price += 1
            continue

        try:
            price_val = float(price)
        except (TypeError, ValueError):
            skipped_price += 1
            continue

        sample_prices.append(price_val)

        if price_val > max_price:
            skipped_price += 1
            continue

        rendered_text = format_deal_post(flight, lang=lang)
        existing_key, existing_entry = _find_existing_entry(posted, flight, lang=lang)

        if existing_entry is not None and not force_republish:
            msg_id = existing_entry.get("message_id")
            if update_in_place and msg_id and _has_deal_changed(existing_entry, price_val, flight, rendered_text):
                dest = str(flight.get("destination") or "").strip().upper()
                candidates.append((price_val, dest, flight, existing_key, existing_entry))
            else:
                skipped_dup += 1
            continue

        dest = str(flight.get("destination") or "").strip().upper()
        candidates.append((price_val, dest, flight, None, None))

    candidates.sort(key=lambda item: item[0])

    seen_destinations_in_run: set[str] = set()
    selected_for_run: list[tuple[float, dict, str | None, dict | None]] = []

    for price_val, dest, flight, existing_key, existing_entry in candidates:
        if dest and dest in seen_destinations_in_run:
            skipped_city += 1
            continue
        if len(selected_for_run) >= max_posts:
            skipped_cap += 1
            continue
        if dest:
            seen_destinations_in_run.add(dest)
        selected_for_run.append((price_val, flight, existing_key, existing_entry))

    for idx, (price_val, flight, existing_key, existing_entry) in enumerate(selected_for_run):
        route_key = make_route_key(flight, lang=lang)
        dest = str(flight.get("destination") or "").strip().upper()
        text = format_deal_post(flight, lang=lang)
        is_update = existing_entry is not None and existing_entry.get("message_id") is not None

        if dry_run:
            action = "UPDATE" if is_update else "PUBLISH"
            print(f"[DRY_RUN] Would {action} key={route_key} photo={send_photo}:\n{text}\n---")
            if is_update:
                updated_count += 1
            else:
                new_count += 1
            continue

        if idx > 0 and send_delay > 0:
            time.sleep(send_delay)

        if is_update:
            target_msg_id = int(existing_entry["message_id"])
            entry_is_photo = bool(existing_entry.get("is_photo", send_photo))
            try:
                msg_id = edit_channel_post(
                    message_id=target_msg_id,
                    text=text,
                    is_photo=entry_is_photo,
                    disable_web_page_preview=disable_preview,
                )
                posted_is_photo = entry_is_photo
            except RuntimeError as exc:
                print(f"TG edit failed for key={route_key}, publishing fresh post: {exc}")
                is_update = False

        if not is_update:
            if send_photo:
                msg_id, posted_is_photo = send_channel_photo(
                    text=text,
                    destination_code=dest,
                    disable_web_page_preview=disable_preview,
                )
            else:
                msg_id = send_channel_message(
                    text=text,
                    disable_web_page_preview=disable_preview,
                )
                posted_is_photo = False

        if existing_key and existing_key != route_key and existing_key in posted:
            del posted[existing_key]

        try:
            transfers_val = int(flight.get("number_of_changes") or 0)
        except (TypeError, ValueError):
            transfers_val = 0

        posted[route_key] = {
            "message_id": msg_id,
            "is_photo": posted_is_photo,
            "price": price_val,
            "airline": str(flight.get("airline") or "").strip().upper(),
            "transfers": transfers_val,
            "lang": lang,
            "departure_at": str(flight.get("departure_at") or "")[:10],
            "return_at": str(flight.get("return_at") or "")[:10],
            "text": text,
        }

        if is_update:
            updated_count += 1
        else:
            new_count += 1

        save_state(state_path, state)

    min_price_str = f"{min(sample_prices):.2f}" if sample_prices else "n/a"
    max_price_seen_str = f"{max(sample_prices):.2f}" if sample_prices else "n/a"

    print(
        f"STATUS=OK | LANG={lang} | STATE={state_path} | MAX_PRICE={max_price:.2f} | "
        f"FETCHED={fetched_count} | SKIP_NO_DATE={skipped_no_date} | "
        f"SKIP_PRICE={skipped_price} | SKIP_DUP={skipped_dup} | "
        f"SKIP_CITY={skipped_city} | SKIP_CAP={skipped_cap} | "
        f"PUBLISHED={new_count} | UPDATED={updated_count} | "
        f"SEEN_PRICES={min_price_str}..{max_price_seen_str}"
    )

    if new_count == 0 and updated_count == 0:
        if fetched_count == 0:
            print("REASON=ZERO: Travelpayouts returned 0 flights.")
        elif skipped_no_date == fetched_count:
            print("REASON=ZERO: None of the fetched flights had valid upcoming departure dates.")
        elif skipped_dup > 0:
            print("REASON=ZERO: Remaining cheap flights were already posted and unchanged (SKIP_DUP).")
        else:
            print("REASON=ZERO: No flights matched publication criteria.")


if __name__ == "__main__":
    run()
