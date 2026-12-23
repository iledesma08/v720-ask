"""Local Córdoba clock and V720 camera unixTimer offset helper."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

try:
    _CORDOBA_TZ = ZoneInfo("America/Argentina/Cordoba")
except Exception:  # noqa: BLE001
    _CORDOBA_TZ = timezone(timedelta(hours=-3), "ART")


def cordoba_now() -> datetime:
    """Current aware wall time in America/Argentina/Cordoba.

    Falls back to fixed UTC-3 (Córdoba has no DST) when the tz database
    is unavailable, e.g. slim containers without tzdata.
    """
    return datetime.now(_CORDOBA_TZ)


def camera_unix_timer(epoch: float | None = None) -> int:
    """Return Unix seconds shifted by the zone's UTC offset at that instant.

    The V720 app adds the local UTC offset to epoch seconds because the
    camera treats ``unixTimer`` as local wall time (e.g. UTC-3 shifts by
    -10800s so ``1790000000`` becomes ``1789989200``).
    """
    now = (
        cordoba_now()
        if epoch is None
        else datetime.fromtimestamp(epoch, tz=_CORDOBA_TZ)
    )
    offset = now.utcoffset() or timedelta(0)
    return int(now.timestamp() + offset.total_seconds())
