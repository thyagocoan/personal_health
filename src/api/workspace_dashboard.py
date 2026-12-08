"""Coverage-aware summaries of synthetic owner records."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .timeline import daily_timeline


def dashboard(
    start: date,
    days: int,
    timezone: str,
    wearables: list[dict],
    insoles: list[dict],
    pages: dict[str, dict],
) -> dict:
    if days not in {1, 7}:
        raise ValueError("Choose a daily or weekly period")
    zone = ZoneInfo(timezone)
    result = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        iso_day = day.isoformat()
        wearable = daily_timeline(wearables, day, timezone)
        row = {
            "day": iso_day,
            "day_seconds": wearable["day_seconds"],
            "wearables": {
                "observations": len(wearable["events"]),
                "source_ids": sorted({event["import_id"] for event in wearable["events"]}),
                "untimed_records": wearable["untimed_records_excluded"],
            },
            "insole_ids": [
                item["id"]
                for item in insoles
                if datetime.fromisoformat(item["started_at"]).astimezone(zone).date() == day
            ],
            "diaries": [],
            "training": [],
            "hydration": [],
            "rehab": [],
        }
        for family in ("diary", "training", "capture", "rehab"):
            for record in pages[family]["records"]:
                payload = record["payload"]
                source = {"id": record["id"], "revision": record["revision"]}
                if family == "rehab":
                    count = sum(entry["day"] == iso_day for entry in payload["diary"]["entries"])
                    if count:
                        row["rehab"].append(source | {"entries": count})
                elif payload.get("day") == iso_day:
                    if family == "diary":
                        row["diaries"].append(
                            source
                            | {
                                "energy": payload["calculation"]["totals"]["energy_kcal"],
                            }
                        )
                    elif family == "training":
                        row["training"].append(
                            source
                            | {
                                "sport": payload["sport"],
                                "planned_minutes": payload.get("planned_minutes"),
                                "completed_minutes": payload.get("completed_minutes"),
                            }
                        )
                    elif payload.get("entry", {}).get("volume_ml") is not None:
                        row["hydration"].append(source | {"ml": payload["entry"]["volume_ml"]})
        result.append(row)
    return {
        "synthetic": True,
        "timezone": timezone,
        "days": result,
        "incomplete_sources": sorted(family for family, page in pages.items() if page.get("next")),
    }
