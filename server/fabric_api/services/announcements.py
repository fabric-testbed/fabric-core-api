"""Async announcements queries + legacy-exact serialization.

The legacy handler's eight filter branches reduce to an AND of the present
filters; the pagination replicates flask_sqlalchemy .paginate() driven by the
legacy page computation int((offset + limit) / limit) — which floors the
effective row offset to a multiple of limit while echoing the RAW offset in
the envelope and links (the documented page-math quirk).

Serialization quirks preserved (all empirically pinned):
* falsy-value collapse: '' -> None (button/link/background_image_url) and
  sequence 0 -> None, then delete_none drops them at INDENT=0;
* str(None) start_date: a NULL start_date serializes as the string "None";
* datetimes as str(datetime): "2026-02-20 08:30:00+00:00" (asyncpg returns
  the same tz-aware UTC datetimes psycopg2 does);
* links interpolate raw values: Python bool str ("True"/"False"), no URL
  encoding, trailing '&' before offset/limit.
"""

import math

from sqlalchemy import func, select

from swagger_server.database.models.announcements import FabricAnnouncements

from fabric_api import config


def _filters(announcement_type, is_active, search):
    out = []
    if announcement_type:
        out.append(FabricAnnouncements.announcement_type == announcement_type)
    if type(is_active) == bool:
        out.append(FabricAnnouncements.is_active.is_(is_active))
    if search:
        out.append(FabricAnnouncements.title.ilike("%" + search + "%"))
    return out


def _serialize_item(item) -> dict:
    return {
        "announcement_type": item.announcement_type.name,
        "background_image_url": item.background_image_url
        if item.background_image_url
        else None,
        "button": item.button if item.button else None,
        "content": item.content,
        "display_date": str(item.display_date) if item.display_date else None,
        "end_date": str(item.end_date) if item.end_date else None,
        "is_active": item.is_active,
        "link": item.link if item.link else None,
        "sequence": int(item.sequence) if item.sequence else None,
        "start_date": str(item.start_date),
        "title": item.title,
        "uuid": str(item.uuid),
    }


def _links_base(announcement_type, is_active, search) -> str:
    server_url = config.server_url()
    if announcement_type and type(is_active) == bool and search:
        return (
            "{0}/announcements?announcement_type={1}&is_active={2}&search={3}&".format(
                server_url, announcement_type, is_active, search
            )
        )
    elif announcement_type and type(is_active) == bool:
        return "{0}/announcements?announcement_type={1}&is_active={2}&".format(
            server_url, announcement_type, is_active
        )
    elif announcement_type and search:
        return "{0}/announcements?announcement_type={1}&search={2}&".format(
            server_url, announcement_type, search
        )
    elif type(is_active) == bool and search:
        return "{0}/announcements?is_active={1}&search={2}&".format(
            server_url, is_active, search
        )
    elif announcement_type:
        return "{0}/announcements?announcement_type={1}&".format(
            server_url, announcement_type
        )
    elif type(is_active) == bool:
        return "{0}/announcements?is_active={1}&".format(server_url, is_active)
    elif search:
        return "{0}/announcements?search={1}&".format(server_url, search)
    return "{0}/announcements?".format(server_url)


async def list_announcements(
    session, announcement_type, is_active, search, offset, limit
) -> dict:
    filters = _filters(announcement_type, is_active, search)

    page = int((offset + limit) / limit)
    items_stmt = (
        select(FabricAnnouncements)
        .where(*filters)
        .order_by(FabricAnnouncements.start_date.desc())
        .limit(limit)
        .offset((page - 1) * limit)
    )
    items = (await session.scalars(items_stmt)).all()
    total = (
        await session.scalar(
            select(func.count()).select_from(FabricAnnouncements).where(*filters)
        )
    ) or 0

    pages = math.ceil(total / limit) if limit else 0
    has_next = page < pages
    has_prev = page > 1

    base = _links_base(announcement_type, is_active, search)
    url_offset_limit = "{0}offset={1}&limit={2}"
    links = {
        "first": url_offset_limit.format(base, 0, limit) if pages > 0 else None,
        "last": url_offset_limit.format(base, int((pages - 1) * limit), limit)
        if pages > 0
        else None,
        "next": url_offset_limit.format(base, int(offset + limit), limit)
        if has_next
        else None,
        "prev": url_offset_limit.format(base, int(offset - limit), limit)
        if has_prev
        else None,
    }

    results = [_serialize_item(item) for item in items]
    return {
        "limit": limit,
        "links": links,
        "offset": offset,
        "results": results,
        "size": len(results),
        "status": 200,
        "total": total,
        "type": "announcements",
    }


async def get_announcement(session, uuid: str) -> dict:
    """Return the details envelope, or None when no row matches."""
    item = await session.scalar(
        select(FabricAnnouncements).where(FabricAnnouncements.uuid == uuid)
    )
    if item is None:
        return None
    # the uuid handler skips the int() cast on sequence; same wire result
    return {
        "results": [_serialize_item(item)],
        "size": 1,
        "status": 200,
        "type": "announcements.details",
    }
