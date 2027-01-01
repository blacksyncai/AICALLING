"""Read-only audit: the platform's numbers against each carrier's inventory, and Plivo's renewals.

Nothing is bought, released or changed. The report is exposed on /api/health with numbers masked to the last
four digits and accounts by id, so it carries no customer names.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import structlog
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models.billing import PhoneNumber

log = structlog.get_logger(__name__)
REPORT: dict = {}


def _mask(n: str) -> str:
    return "••" + (n or "")[-4:]


def _day(v) -> date | None:
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


async def _plivo_objects() -> list[dict]:
    from app.services import plivo

    if not plivo.ready():
        return []
    out = []
    for page in range(50):
        data = await plivo._request("GET", "Number/", params={"limit": 20, "offset": page * 20})
        out += [o for o in data.get("objects") or [] if isinstance(o, dict)]
        if not (data.get("meta") or {}).get("next"):
            break
    return out


async def run() -> dict:
    from app.services import telephony

    today = datetime.now(timezone.utc).date()
    report: dict = {"checked_at": datetime.now(timezone.utc).isoformat()}
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(PhoneNumber))).scalars().all()
    active = [r for r in rows if r.status == "active"]
    by_number = {r.number: r for r in active}
    report["platform"] = {"active": len(active),
                          "by_carrier": {c: sum(1 for r in active if (r.carrier or "twilio") == c)
                                         for c in sorted({r.carrier or "twilio" for r in active})},
                          "released_last_45_days": sum(1 for r in rows if r.status != "active" and r.released_at
                                                       and (r.released_at if r.released_at.tzinfo else r.released_at.replace(tzinfo=timezone.utc)) >= datetime.now(timezone.utc) - timedelta(days=45)),
                          "accounts": len({r.org_id for r in active})}

    # Plivo: every number with its renewal date.
    try:
        objs = await _plivo_objects()
        plivo_rows = []
        for o in objs:
            num = "+" + str(o.get("number") or "").lstrip("+")
            renew, added = _day(o.get("renewal_date")), _day(o.get("added_on"))
            row = by_number.get(num)
            plivo_rows.append({
                "number": _mask(num), "added_on": str(added) if added else None,
                "renewal_date": str(renew) if renew else None,
                "monthly_rate": o.get("monthly_rental_rate"),
                # Bought over a month ago and the next renewal is still ahead: the last renewal went through.
                "renewed": bool(added and renew and added <= today - timedelta(days=28) and renew >= today),
                "renews_in_7_days": bool(renew and today <= renew <= today + timedelta(days=7)),
                "past_due": bool(renew and renew < today),
                "on_platform": bool(row and (row.carrier or "") == "plivo"),
                "platform_carrier_mismatch": bool(row and (row.carrier or "") != "plivo"),
                "org_id": str(row.org_id) if row else None,
                "auto_refresh": bool(row and row.auto_refresh),
                "swap_at": row.auto_refresh_at.isoformat() if row and row.auto_refresh_at else None,
                "created_on_platform": str(row.created_at.date()) if row and row.created_at else None,
            })
        plivo_set = {"+" + str(o.get("number") or "").lstrip("+") for o in objs}
        missing = [r for r in active if r.carrier == "plivo" and r.number not in plivo_set]
        report["plivo"] = {
            "total": len(plivo_rows),
            "monthly_cost": round(sum(float(o.get("monthly_rental_rate") or 0) for o in objs), 2),
            "renewed": sum(1 for r in plivo_rows if r["renewed"]),
            "renews_in_7_days": sum(1 for r in plivo_rows if r["renews_in_7_days"]),
            "past_due_renewal": sum(1 for r in plivo_rows if r["past_due"]),
            "under_a_month_old": sum(1 for r in plivo_rows if r["added_on"] and _day(r["added_on"]) > today - timedelta(days=28)),
            "on_platform": sum(1 for r in plivo_rows if r["on_platform"]),
            "not_on_platform": [r for r in plivo_rows if not r["on_platform"]],
            "platform_says_plivo_but_missing": [{"number": _mask(r.number), "org_id": str(r.org_id),
                                                 "missing_since": r.provider_missing_since.isoformat()
                                                 if r.provider_missing_since else None} for r in missing],
            "numbers": plivo_rows,
        }
        try:
            from app.services import plivo as plivo_api
            acct = await plivo_api._request("GET", "")
            report["plivo"]["balance_usd"] = round(float(acct.get("cash_credits") or 0), 2)
            report["plivo"]["balance_checked_at"] = datetime.now(timezone.utc).isoformat()
        except Exception as exc:
            report["plivo"]["balance_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    except Exception as exc:
        report["plivo"] = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    # Other carriers: what each account holds versus what the platform shows.
    try:
        warnings: list[str] = []
        owned = await telephony.list_owned(warnings)
        for carrier in sorted({o["carrier"] for o in owned}):
            have = {o["number"] for o in owned if o["carrier"] == carrier}
            plat = {r.number for r in active if (r.carrier or "twilio") == carrier}
            report["plivo_inventory_check" if carrier == "plivo" else carrier] = {"total": len(have), "on_platform": len(have & plat),
                               "not_on_platform": sorted(_mask(n) for n in have - plat),
                               "platform_but_missing": sorted(_mask(n) for n in plat - have)}
        if warnings:
            report["carrier_warnings"] = warnings
    except Exception as exc:
        report["other_carriers_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    from app.services.phone_pack import LAST_RUN
    report["swap_worker"] = dict(LAST_RUN)
    REPORT.clear()
    REPORT.update(report)
    log.info("number_audit_done", plivo=report.get("plivo", {}).get("total"), platform=len(active))
    return report
