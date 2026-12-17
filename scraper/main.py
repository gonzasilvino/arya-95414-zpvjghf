import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
GAMES_FILE = ROOT_DIR / "games.json"
HISTORY_DIR = ROOT_DIR / "history"
REQUEST_TIMEOUT = 15


def fetch_steam_price(appid: str, country: str) -> Optional[float]:
    url = "https://store.steampowered.com/api/appdetails"
    params = {"appids": appid, "cc": country, "filters": "price_overview"}
    resp = requests.get(url, params=params, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    payload = resp.json()

    app_data = payload.get(str(appid), {})
    if not app_data.get("success"):
        return None

    overview = app_data.get("data", {}).get("price_overview")
    if not overview or "final" not in overview:
        return None

    return round(overview["final"] / 100.0, 2)


def fetch_eshop_prices(nsuids: list[str], country: str, lang: str) -> dict[str, Optional[float]]:
    results: dict[str, Optional[float]] = {nsuid: None for nsuid in nsuids}
    if not nsuids:
        return results

    # Nintendo's price endpoint accepts comma-separated NSUIDs in batches
    batch_size = 50
    for i in range(0, len(nsuids), batch_size):
        batch = nsuids[i : i + batch_size]
        url = "https://api.ec.nintendo.com/v1/price"
        params = {
            "country": country,
            "lang": lang,
            "ids": ",".join(batch),
        }
        resp = requests.get(url, params=params, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()

        for item in data.get("prices", []):
            nsuid = str(item.get("title_id", ""))
            if nsuid not in results:
                continue

            discount = item.get("discount_price")
            regular = item.get("regular_price")

            raw_price = None
            if discount and discount.get("raw_value") is not None:
                raw_price = discount["raw_value"]
            elif regular and regular.get("raw_value") is not None:
                raw_price = regular["raw_value"]

            if raw_price is not None:
                results[nsuid] = round(float(raw_price), 2)

    return results


def send_ntfy_alert(
    topic: str,
    game_name: str,
    price: float,
    currency: str,
    store_label: str,
    store_url: Optional[str] = None,
) -> None:
    payload: dict = {
        "topic": topic,
        "title": game_name,
        "message": f"{price:.2f} {currency} ({store_label})",
        "tags": ["video_game", "money_with_wings"],
        "priority": 4,
    }
    if store_url:
        payload["click"] = store_url
        payload["actions"] = [{"action": "view", "label": f"Open {store_label}", "url": store_url}]

    resp = requests.post("https://ntfy.sh", json=payload, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()


def load_game_history(game: dict, currency: str) -> dict:
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    path = HISTORY_DIR / f"{game['id']}.json"

    if path.exists():
        with path.open("r", encoding="utf-8") as f:
            history = json.load(f)
    else:
        history = {
            "id": game["id"],
            "name": game["name"],
            "currency": currency,
            "last_notified": {"steam": None, "eshop": None},
            "entries": [],
        }

    history["name"] = game["name"]
    history["currency"] = currency
    history.setdefault("last_notified", {"steam": None, "eshop": None})
    history.setdefault("entries", [])
    return history


def save_game_history(game_id: str, history: dict) -> None:
    path = HISTORY_DIR / f"{game_id}.json"
    with path.open("w", encoding="utf-8") as f:
        json.dump(history, f, indent=2, ensure_ascii=False)
        f.write("\n")


def evaluate_store_alert(
    store_key: str,
    store_label: str,
    current_price: Optional[float],
    threshold: float,
    last_notified: dict,
    ntfy_topic: Optional[str],
    game_name: str,
    currency: str,
    store_url: Optional[str],
) -> None:
    if current_price is None:
        return

    previous_alert_price = last_notified.get(store_key)

    if current_price <= threshold:
        if previous_alert_price is None or current_price < previous_alert_price:
            print(f"[ALERT] {game_name} ({store_label}): {current_price:.2f} {currency} <= {threshold:.2f}")
            if ntfy_topic:
                send_ntfy_alert(ntfy_topic, game_name, current_price, currency, store_label, store_url)
            last_notified[store_key] = current_price
    else:
        # Price rose back above threshold; allow future alerts on the next drop
        last_notified[store_key] = None


def main() -> None:
    with GAMES_FILE.open("r", encoding="utf-8") as f:
        config = json.load(f)

    country = config.get("country", "FR")
    lang = config.get("lang", "fr")
    currency = config.get("currency", "EUR")
    games = config.get("games", [])
    ntfy_topic = os.environ.get("NTFY_TOPIC_SALES")
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    nsuids = [str(g["eshop_nsuid"]) for g in games if g.get("eshop_nsuid")]
    eshop_prices = fetch_eshop_prices(nsuids, country=country, lang=lang)

    for game in games:
        game_id = game["id"]
        game_name = game["name"]
        threshold = float(game["threshold"])

        steam_price: Optional[float] = None
        if game.get("steam_appid"):
            appid = str(game["steam_appid"])
            try:
                steam_price = fetch_steam_price(appid, country=country)
            except requests.RequestException as exc:
                print(f"[WARN] Steam fetch failed for {game_name} ({appid}): {exc}")
            time.sleep(0.5)

        eshop_price: Optional[float] = None
        if game.get("eshop_nsuid"):
            eshop_price = eshop_prices.get(str(game["eshop_nsuid"]))

        history = load_game_history(game, currency=currency)
        history["entries"].append(
            {
                "timestamp": now_iso,
                "steam": steam_price,
                "eshop": eshop_price,
            }
        )

        if game.get("steam_appid"):
            evaluate_store_alert(
                store_key="steam",
                store_label="Steam",
                current_price=steam_price,
                threshold=threshold,
                last_notified=history["last_notified"],
                ntfy_topic=ntfy_topic,
                game_name=game_name,
                currency=currency,
                store_url=f"https://store.steampowered.com/app/{game['steam_appid']}/",
            )

        if game.get("eshop_nsuid"):
            evaluate_store_alert(
                store_key="eshop",
                store_label="Nintendo eShop",
                current_price=eshop_price,
                threshold=threshold,
                last_notified=history["last_notified"],
                ntfy_topic=ntfy_topic,
                game_name=game_name,
                currency=currency,
                store_url=None,
            )

        save_game_history(game_id, history)
        print(f"[OK] {game_name}: Steam={steam_price}, eShop={eshop_price}")


if __name__ == "__main__":
    main()
