"""Statistics export: weekly and monthly distance, charged energy and consumption.

The ``export_statistics`` service reads Home Assistant's long-term
statistics for one vehicle and writes an Excel workbook with one sheet per
period (weeks and months).  Each row holds the distance driven, the energy
charged and the average consumption (kWh/100 km) for that period.

The data comes from the recorder, so the report covers everything HA has
recorded for the sensors, not only what the BYD cloud currently reports.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from homeassistant.components import persistent_notification
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

SERVICE_EXPORT_STATISTICS = "export_statistics"

# Folder below ``/config/www`` for the workbooks.  It is also served under
# ``EXPORT_URL`` so the download link works without restarting HA (``/local``
# only exists when ``www`` was present at startup).
EXPORT_SUBDIR = "byd_statistiken"
EXPORT_URL = "/byd_vehicle_statistiken"
_STATIC_REGISTERED = f"{DOMAIN}_statistics_static_path"
DEFAULT_MONTHS_BACK = 12

Period = Literal["week", "month"]

_MONTHS_DE = (
    "Januar",
    "Februar",
    "März",
    "April",
    "Mai",
    "Juni",
    "Juli",
    "August",
    "September",
    "Oktober",
    "November",
    "Dezember",
)


# ------------------------------------------------------------------
# Rows
# ------------------------------------------------------------------


@dataclass
class ReportRow:
    """One period of the report."""

    period_start: date
    start: date  # first day shown (clipped to the requested range)
    end: date  # last day shown, inclusive
    distance_km: float | None
    energy_kwh: float | None
    vehicle_consumption: float | None

    @property
    def consumption(self) -> float | None:
        """kWh per 100 km from charged energy and distance."""
        if not self.distance_km or self.energy_kwh is None:
            return None
        return self.energy_kwh / self.distance_km * 100


def period_label(start: date, period: Period) -> str:
    """Human-readable German label for a period starting on ``start``."""
    if period == "week":
        iso = start.isocalendar()
        return f"KW {iso[1]:02d}/{iso[0]}"
    return f"{_MONTHS_DE[start.month - 1]} {start.year}"


def period_end(start: date, period: Period) -> date:
    """Last day (inclusive) of the period that starts on ``start``."""
    if period == "week":
        return start + timedelta(days=6)
    next_month = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return next_month - timedelta(days=1)


def _row_start(row: dict[str, Any]) -> date:
    start = row["start"]
    if isinstance(start, (int, float)):
        start = dt_util.utc_from_timestamp(start)
    return dt_util.as_local(start).date()


def build_rows(
    period: Period,
    distance: list[dict[str, Any]],
    energy: list[dict[str, Any]],
    consumption: list[dict[str, Any]],
    first_day: date | None = None,
    last_day: date | None = None,
) -> list[ReportRow]:
    """Merge the recorder rows of the three statistics into report rows.

    ``first_day``/``last_day`` clip the shown dates of partial periods at the
    edges of the requested range (a week starting before the range, or the
    still-running month).
    """
    by_start: dict[date, dict[str, float | None]] = {}
    for key, stats, field in (
        ("distance", distance, "change"),
        ("energy", energy, "change"),
        ("consumption", consumption, "mean"),
    ):
        for row in stats:
            value = row.get(field)
            by_start.setdefault(_row_start(row), {})[key] = (
                None if value is None else float(value)
            )

    rows: list[ReportRow] = []
    for start in sorted(by_start):
        values = by_start[start]
        distance_km = values.get("distance")
        energy_kwh = values.get("energy")
        # Odometer resets or recorder glitches can produce negative changes.
        if distance_km is not None and distance_km < 0:
            distance_km = None
        if energy_kwh is not None and energy_kwh < 0:
            energy_kwh = None
        shown_start = max(start, first_day) if first_day else start
        shown_end = period_end(start, period)
        if last_day:
            shown_end = min(shown_end, last_day)
        rows.append(
            ReportRow(
                period_start=start,
                start=shown_start,
                end=shown_end,
                distance_km=distance_km,
                energy_kwh=energy_kwh,
                vehicle_consumption=values.get("consumption"),
            )
        )
    return rows


# ------------------------------------------------------------------
# Entity lookup
# ------------------------------------------------------------------


@dataclass
class ReportEntities:
    """The statistics the report reads for one vehicle."""

    vehicle_name: str
    distance: str
    energy: str | None
    consumption: str | None


def _sensor_entries(hass: HomeAssistant, device_id: str) -> list[er.RegistryEntry]:
    registry = er.async_get(hass)
    return [
        entry
        for entry in er.async_entries_for_device(registry, device_id)
        if entry.domain == "sensor" and entry.disabled_by is None
    ]


def _find_distance(entries: list[er.RegistryEntry]) -> str | None:
    # Prefer the realtime odometer, fall back to the energy-endpoint one.
    for suffix in ("_realtime_total_mileage", "_energy_cumulative_total_mileage"):
        for entry in entries:
            if entry.unique_id.endswith(suffix):
                return entry.entity_id
    return None


def _find_energy(entries: list[er.RegistryEntry]) -> str | None:
    """A cumulative charged-energy sensor (device class energy, in kWh/Wh)."""
    for entry in entries:
        device_class = entry.device_class or entry.original_device_class
        if device_class == "energy":
            return entry.entity_id
    return None


def _find_consumption(entries: list[er.RegistryEntry]) -> str | None:
    for entry in entries:
        if entry.unique_id.endswith("_last_50km_avg_ev_consumption"):
            return entry.entity_id
    return None


def resolve_entities(hass: HomeAssistant, call: ServiceCall) -> ReportEntities:
    """Pick the statistics for the targeted vehicle, honouring overrides."""
    device_id = call.data.get("device_id")
    if isinstance(device_id, list):
        if len(device_id) != 1:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="one_vehicle_only"
            )
        device_id = device_id[0]

    device = dr.async_get(hass).async_get(device_id) if device_id else None
    if device is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="one_vehicle_only"
        )
    entries = _sensor_entries(hass, device.id)

    distance = call.data.get("distance_entity") or _find_distance(entries)
    if not distance:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="statistics_no_distance"
        )
    return ReportEntities(
        vehicle_name=device.name_by_user or device.name or "BYD",
        distance=distance,
        energy=call.data.get("energy_entity") or _find_energy(entries),
        consumption=(call.data.get("consumption_entity") or _find_consumption(entries)),
    )


# ------------------------------------------------------------------
# Statistics
# ------------------------------------------------------------------


def _report_range(call: ServiceCall) -> tuple[datetime, datetime]:
    now = dt_util.now()
    start_date: date | None = call.data.get("start_date")
    end_date: date | None = call.data.get("end_date")
    if isinstance(start_date, str):
        start_date = date.fromisoformat(start_date)
    if isinstance(end_date, str):
        end_date = date.fromisoformat(end_date)

    if start_date is None:
        first_of_month = now.date().replace(day=1)
        year = first_of_month.year
        month = first_of_month.month - DEFAULT_MONTHS_BACK
        while month < 1:
            month += 12
            year -= 1
        start_date = first_of_month.replace(year=year, month=month)
    start = dt_util.start_of_local_day(start_date)
    end = (
        dt_util.start_of_local_day(end_date + timedelta(days=1))
        if end_date is not None
        else now
    )
    if end <= start:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="statistics_bad_range"
        )
    return start, end


def _fetch(
    hass: HomeAssistant,
    start: datetime,
    end: datetime,
    period: Period,
    entities: ReportEntities,
) -> dict[str, list[dict[str, Any]]]:
    """Read the period statistics (runs in the recorder executor)."""
    result: dict[str, list[dict[str, Any]]] = {}
    sums = {entities.distance}
    if entities.energy:
        sums.add(entities.energy)
    stats = statistics_during_period(
        hass,
        start,
        end,
        sums,
        period,
        {"distance": "km", "energy": "kWh"},
        {"change"},
    )
    result.update({k: [dict(r) for r in v] for k, v in stats.items()})
    if entities.consumption:
        stats = statistics_during_period(
            hass,
            start,
            end,
            {entities.consumption},
            period,
            None,
            {"mean"},
        )
        result.update({k: [dict(r) for r in v] for k, v in stats.items()})
    return result


# ------------------------------------------------------------------
# Workbook
# ------------------------------------------------------------------

_HEADERS = (
    "Zeitraum",
    "Von",
    "Bis",
    "Gefahrene km",
    "Geladene kWh",
    "Ø Verbrauch kWh/100 km (geladen)",
    "Ø Verbrauch kWh/100 km (laut Fahrzeug)",
)
_WIDTHS = (16, 12, 12, 14, 14, 18, 18)


def _write_sheet(ws: Any, period: Period, rows: list[ReportRow]) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill

    bold = Font(bold=True)
    header_fill = PatternFill("solid", fgColor="DDEBF7")
    ws.append(_HEADERS)
    for cell in ws[1]:
        cell.font = bold
        cell.fill = header_fill
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    for idx, width in enumerate(_WIDTHS, start=1):
        ws.column_dimensions[chr(64 + idx)].width = width
    ws.freeze_panes = "A2"

    for row in rows:
        line = ws.max_row + 1
        ws.append(
            [
                period_label(row.period_start, period),
                row.start,
                row.end,
                None if row.distance_km is None else round(row.distance_km, 1),
                None if row.energy_kwh is None else round(row.energy_kwh, 2),
                f"=IF(AND(ISNUMBER(D{line}),ISNUMBER(E{line}),D{line}>0),"
                f'E{line}/D{line}*100,"")',
                (
                    None
                    if row.vehicle_consumption is None
                    else round(row.vehicle_consumption, 1)
                ),
            ]
        )

    last = ws.max_row
    if rows:
        ws.auto_filter.ref = f"A1:G{last}"
    total = last + 1
    first = 2
    ws.append(
        [
            "Summe",
            None,
            None,
            f"=SUM(D{first}:D{last})" if rows else 0,
            f"=SUM(E{first}:E{last})" if rows else 0,
            f'=IF(D{total}>0,E{total}/D{total}*100,"")',
            None,
        ]
    )
    for cell in ws[total]:
        cell.font = bold

    for line in range(first, total + 1):
        ws[f"B{line}"].number_format = "DD.MM.YYYY"
        ws[f"C{line}"].number_format = "DD.MM.YYYY"
        ws[f"D{line}"].number_format = "#,##0.0"
        ws[f"E{line}"].number_format = "#,##0.00"
        ws[f"F{line}"].number_format = "0.0"
        ws[f"G{line}"].number_format = "0.0"


def write_workbook(
    path: Path,
    entities: ReportEntities,
    start: datetime,
    end: datetime,
    weeks: list[ReportRow],
    months: list[ReportRow],
) -> None:
    """Write the report workbook (blocking, call from an executor)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws_months = wb.active
    ws_months.title = "Monate"
    _write_sheet(ws_months, "month", months)
    _write_sheet(wb.create_sheet("Wochen"), "week", weeks)

    info = wb.create_sheet("Info")
    info.column_dimensions["A"].width = 28
    info.column_dimensions["B"].width = 60
    for line in (
        ("Fahrzeug", entities.vehicle_name),
        ("Zeitraum von", dt_util.as_local(start).strftime("%d.%m.%Y")),
        (
            "Zeitraum bis",
            (dt_util.as_local(end) - timedelta(seconds=1)).strftime("%d.%m.%Y"),
        ),
        ("Erstellt am", dt_util.now().strftime("%d.%m.%Y %H:%M")),
        ("Quelle Kilometer", entities.distance),
        ("Quelle geladene Energie", entities.energy or "nicht vorhanden"),
        ("Quelle Verbrauch laut Fahrzeug", entities.consumption or "nicht vorhanden"),
        (
            "Hinweis",
            "Ø Verbrauch (geladen) = geladene kWh / gefahrene km × 100, "
            "inklusive Ladeverluste. Ø Verbrauch laut Fahrzeug ist der "
            "Mittelwert des Fahrzeugwerts für die letzten 50 km im Zeitraum.",
        ),
    ):
        info.append(line)
        info.cell(row=info.max_row, column=1).font = Font(bold=True)

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


# ------------------------------------------------------------------
# Service
# ------------------------------------------------------------------


async def _async_download_url(hass: HomeAssistant, export_dir: Path) -> str:
    """Serve the export folder and return its URL prefix."""
    if hass.data.get(_STATIC_REGISTERED):
        return EXPORT_URL
    if getattr(hass, "http", None) is None:
        return f"/local/{EXPORT_SUBDIR}"
    from homeassistant.components.http import StaticPathConfig

    await hass.async_add_executor_job(
        lambda: export_dir.mkdir(parents=True, exist_ok=True)
    )
    await hass.http.async_register_static_paths(
        [StaticPathConfig(EXPORT_URL, str(export_dir), False)]
    )
    hass.data[_STATIC_REGISTERED] = True
    return EXPORT_URL


async def async_export_statistics(
    hass: HomeAssistant, call: ServiceCall
) -> ServiceResponse:
    """Handle ``byd_vehicle.export_statistics``."""
    entities = resolve_entities(hass, call)
    start, end = _report_range(call)

    recorder = get_instance(hass)
    stats_week = await recorder.async_add_executor_job(
        _fetch, hass, start, end, "week", entities
    )
    stats_month = await recorder.async_add_executor_job(
        _fetch, hass, start, end, "month", entities
    )

    first_day = dt_util.as_local(start).date()
    last_day = (dt_util.as_local(end) - timedelta(seconds=1)).date()

    def _rows(
        period: Period, stats: dict[str, list[dict[str, Any]]]
    ) -> list[ReportRow]:
        return build_rows(
            period,
            stats.get(entities.distance, []),
            stats.get(entities.energy, []) if entities.energy else [],
            stats.get(entities.consumption, []) if entities.consumption else [],
            first_day,
            last_day,
        )

    weeks = _rows("week", stats_week)
    months = _rows("month", stats_month)

    stamp = dt_util.now().strftime("%Y%m%d_%H%M")
    # Files under /local are served without login: a random suffix keeps the
    # URL unguessable.
    filename = (
        f"statistiken_{slugify(entities.vehicle_name)}_{stamp}_"
        f"{secrets.token_hex(4)}.xlsx"
    )
    export_dir = Path(hass.config.path("www", EXPORT_SUBDIR))
    path = export_dir / filename
    try:
        await hass.async_add_executor_job(
            write_workbook, path, entities, start, end, weeks, months
        )
    except OSError as exc:
        raise HomeAssistantError(f"Could not write {path}: {exc}") from exc

    url = f"{await _async_download_url(hass, export_dir)}/{filename}"
    _LOGGER.info("Statistics export for %s written to %s", entities.vehicle_name, path)

    if call.data.get("notify", True):
        missing = (
            ""
            if entities.energy
            else (
                "\n\nEs wurde kein Sensor für geladene Energie gefunden, "
                "die kWh-Spalten sind leer."
            )
        )
        persistent_notification.async_create(
            hass,
            f"Die Statistik-Auswertung für {entities.vehicle_name} ist fertig: "
            f"[{filename}]({url})\n\nGespeichert unter `{path}`.{missing}",
            title="BYD Statistiken",
            notification_id=f"{DOMAIN}_statistics_export",
        )

    return {
        "path": str(path),
        "url": url,
        "weeks": len(weeks),
        "months": len(months),
        "energy_entity": entities.energy,
        "distance_entity": entities.distance,
    }
