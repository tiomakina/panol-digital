"""
API de Reportes — inventario valorizado, historial de préstamos y auditoría.
Endpoint: /api/v1/reports/
"""
import csv
import io
import zipfile
from datetime import date, datetime

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import joinedload
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import require_role
from app.models.audit import AuditLog
from app.models.loan import Loan, LoanStatus
from app.models.maintenance import MaintenanceRecord
from app.models.tool import Tool
from app.models.toolbox import Toolbox
from app.models.user import User
from app.schemas.audit import AuditLogOut
from app.services.depreciation import calculate_current_value
from app.services.report_pdf_service import (
    generate_inventory_pdf,
    generate_loans_pdf,
    generate_maintenance_pdf,
)

router = APIRouter(prefix="/reports", tags=["Reportes"])


_INVENTORY_CSV_COLUMNS = [
    "id", "name", "brand", "category", "serial_number", "location", "supplier",
    "status", "purchase_date", "purchase_cost", "current_value",
    "toolbox_name", "responsible_name", "responsible_color",
]


async def _inventory_rows(db: AsyncSession) -> list[dict]:
    tools = (await db.execute(select(Tool).order_by(Tool.category, Tool.name))).scalars().all()

    # Para herramientas "en_caja", obtener la caja y el mecánico responsable
    # (nombre + color identificador) para mostrarlo en el reporte con tooltip.
    from app.models.toolbox import ToolboxItem
    en_caja_ids = [t.id for t in tools if t.status.value == "en_caja"]
    toolbox_by_tool: dict[int, dict] = {}
    if en_caja_ids:
        items_result = await db.execute(
            select(ToolboxItem)
            .options(
                joinedload(ToolboxItem.toolbox).joinedload(Toolbox.responsible)
            )
            .where(ToolboxItem.tool_id.in_(en_caja_ids))
        )
        for item in items_result.scalars().unique().all():
            tb = item.toolbox
            resp = tb.responsible if tb else None
            toolbox_by_tool[item.tool_id] = {
                "toolbox_name": tb.name if tb else None,
                "responsible_name": resp.full_name if resp else None,
                "responsible_color": resp.identifying_color if resp else None,
            }

    rows = []
    for tool in tools:
        current_value = calculate_current_value(tool)
        tb_info = toolbox_by_tool.get(tool.id, {})
        rows.append(
            {
                "id": tool.id,
                "name": tool.name,
                "brand": tool.brand,
                "category": tool.category,
                "serial_number": tool.serial_number,
                "location": tool.location,
                "supplier": tool.supplier,
                "status": tool.status.value,
                # Info de caja — solo presente cuando status == "en_caja"
                "toolbox_name": tb_info.get("toolbox_name"),
                "responsible_name": tb_info.get("responsible_name"),
                "responsible_color": tb_info.get("responsible_color"),
                "purchase_date": tool.purchase_date.isoformat() if tool.purchase_date else None,
                "purchase_cost": float(tool.purchase_cost) if tool.purchase_cost is not None else None,
                "current_value": float(current_value) if current_value is not None else None,
            }
        )
    return rows


def _inventory_summary(rows: list[dict]) -> list[dict]:
    """
    Agrupa por nombre de herramienta — como puede haber varias unidades del
    mismo modelo distinguidas solo por su número de serie, esto da la
    cantidad total de cada una; las filas de detalle (con serie + ubicación)
    son las que permiten ubicar cada unidad puntual.
    """
    groups: dict[str, dict] = {}
    for row in rows:
        key = row["name"]
        if key not in groups:
            groups[key] = {"name": row["name"], "category": row["category"], "quantity": 0}
        groups[key]["quantity"] += 1
    return sorted(groups.values(), key=lambda g: g["name"])


@router.get("/inventory")
async def inventory_report(db: AsyncSession = Depends(get_db), user: User = Depends(require_role("jefe"))):
    """Inventario valorizado: costo de compra y valor en libros. Solo Jefe — contiene datos financieros."""
    rows = await _inventory_rows(db)
    total_cost = sum(r["purchase_cost"] or 0 for r in rows)
    total_current_value = sum(r["current_value"] or 0 for r in rows)
    return {
        "tools": rows,
        "summary": _inventory_summary(rows),
        "total_purchase_cost": total_cost,
        "total_current_value": total_current_value,
    }


@router.get("/inventory.csv")
async def inventory_report_csv(db: AsyncSession = Depends(get_db), user: User = Depends(require_role("jefe"))):
    """Inventario en CSV. Solo Jefe — contiene costos y valores de depreciación."""
    rows = await _inventory_rows(db)

    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=_INVENTORY_CSV_COLUMNS)
    writer.writeheader()
    writer.writerows(rows)
    buffer.seek(0)

    filename = f"inventario_{date.today().isoformat()}.csv"
    return StreamingResponse(
        iter([buffer.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/inventory.pdf")
async def inventory_report_pdf(db: AsyncSession = Depends(get_db), user: User = Depends(require_role("jefe"))):
    """Inventario en PDF. Solo Jefe — contiene costos y valores de depreciación."""
    rows = await _inventory_rows(db)
    pdf_bytes = generate_inventory_pdf(rows)
    filename = f"inventario_{date.today().isoformat()}.pdf"
    return StreamingResponse(
        iter([pdf_bytes]),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/loans.pdf")
async def loans_report_pdf(
    status_filter: LoanStatus | None = Query(None, alias="status"),
    date_from: date | None = None,
    date_to: date | None = None,
    borrower_id: int | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("encargado")),
):
    """Reporte de préstamos en PDF con branding dinámico, mismos filtros que la vista JSON."""
    stmt = select(Loan)
    if status_filter:
        stmt = stmt.where(Loan.status == status_filter)
    if date_from:
        stmt = stmt.where(Loan.loan_date >= datetime.combine(date_from, datetime.min.time()))
    if date_to:
        stmt = stmt.where(Loan.loan_date <= datetime.combine(date_to, datetime.max.time()))
    if borrower_id:
        stmt = stmt.where(Loan.borrower_id == borrower_id)
    stmt = stmt.order_by(Loan.loan_date.desc())

    loans = (await db.execute(stmt)).scalars().all()
    rows = [
        {
            "id": loan.id,
            "tool": loan.tool.name if loan.tool else None,
            "tool_category": loan.tool.category if loan.tool else None,
            "borrower": loan.borrower.full_name if loan.borrower else None,
            "loan_date": loan.loan_date.isoformat(),
            "due_date": loan.due_date.isoformat(),
            "return_date": loan.return_date.isoformat() if loan.return_date else None,
            "status": loan.status.value,
        }
        for loan in loans
    ]
    pdf_bytes = generate_loans_pdf(rows)
    filename = f"prestamos_{date.today().isoformat()}.pdf"
    return StreamingResponse(
        iter([pdf_bytes]),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


async def _maintenance_rows(db: AsyncSession, status_filter: str | None = None) -> list[dict]:
    """Filas de mantenimiento para PDF y futuras exportaciones."""
    stmt = (
        select(MaintenanceRecord)
        .options(joinedload(MaintenanceRecord.tool))
        .order_by(MaintenanceRecord.sent_date.desc())
    )
    if status_filter:
        stmt = stmt.where(MaintenanceRecord.status == status_filter)
    records = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": r.id,
            "tool_name": r.tool.name if r.tool else None,
            # Los campos del modelo real: provider (proveedor/técnico), reason
            # (motivo), resolved_date (fecha de retorno). El campo "cost" no
            # existe en MaintenanceRecord — se omite en el reporte.
            "reason": r.reason or "",
            "provider": r.provider or "—",
            "sent_date": r.sent_date.isoformat() if r.sent_date else None,
            "resolved_date": r.resolved_date.isoformat() if r.resolved_date else None,
            "status": r.status.value if r.status else None,
        }
        for r in records
    ]


@router.get("/maintenance.pdf")
async def maintenance_report_pdf(
    status: str | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("encargado")),
):
    """Reporte de mantenimiento en PDF con branding dinámico."""
    rows = await _maintenance_rows(db, status_filter=status)
    pdf_bytes = generate_maintenance_pdf(rows)
    filename = f"mantenimiento_{date.today().isoformat()}.pdf"
    return StreamingResponse(
        iter([pdf_bytes]),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/loans")
async def loans_report(
    status_filter: LoanStatus | None = Query(None, alias="status"),
    date_from: date | None = None,
    date_to: date | None = None,
    borrower_id: int | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("encargado")),
):
    """Historial de préstamos, con filtros opcionales de estado, rango de fechas y responsable."""
    stmt = select(Loan)
    if status_filter:
        stmt = stmt.where(Loan.status == status_filter)
    if date_from:
        stmt = stmt.where(Loan.loan_date >= datetime.combine(date_from, datetime.min.time()))
    if date_to:
        stmt = stmt.where(Loan.loan_date <= datetime.combine(date_to, datetime.max.time()))
    if borrower_id:
        stmt = stmt.where(Loan.borrower_id == borrower_id)
    stmt = stmt.order_by(Loan.loan_date.desc())

    loans = (await db.execute(stmt)).scalars().all()
    rows = [
        {
            "id": loan.id,
            "tool": loan.tool.name if loan.tool else None,
            "tool_brand": loan.tool.brand if loan.tool else None,
            "tool_category": loan.tool.category if loan.tool else None,
            "tool_serial_number": loan.tool.serial_number if loan.tool else None,
            "borrower": loan.borrower.full_name if loan.borrower else None,
            "loan_date": loan.loan_date.isoformat(),
            "due_date": loan.due_date.isoformat(),
            "return_date": loan.return_date.isoformat() if loan.return_date else None,
            "status": loan.status.value,
            "return_condition": loan.return_condition.value if loan.return_condition else None,
        }
        for loan in loans
    ]

    # Cantidad de préstamos por herramienta — útil cuando hay varias
    # unidades del mismo modelo (cada una con su propio número de serie)
    # para ver cuál se pide más.
    summary_groups: dict[str, dict] = {}
    for row in rows:
        key = row["tool"] or "—"
        if key not in summary_groups:
            summary_groups[key] = {"tool": key, "quantity": 0}
        summary_groups[key]["quantity"] += 1
    summary = sorted(summary_groups.values(), key=lambda g: g["tool"])

    return {"count": len(loans), "loans": rows, "summary": summary}


@router.get("/audit", response_model=list[AuditLogOut])
async def audit_report(
    entity_type: str | None = None,
    user_id: int | None = None,
    skip: int = 0,
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("jefe")),
):
    """Registro de auditoría forense — solo visible para el Jefe."""
    stmt = select(AuditLog)
    if entity_type:
        stmt = stmt.where(AuditLog.entity_type == entity_type)
    if user_id:
        stmt = stmt.where(AuditLog.user_id == user_id)
    stmt = stmt.order_by(AuditLog.created_at.desc()).offset(skip).limit(limit)

    result = await db.execute(stmt)
    logs = result.scalars().all()

    # La columna "Entidad" del reporte mostraba solo "user #1" (tipo + id),
    # sin nada legible — acá se resuelve un nombre para los tipos de
    # entidad que realmente se auditan (ver entity_type= en el código:
    # solo son "user", "tool" y "toolbox"; "backup" no tiene un id de fila
    # asociado). No es un JOIN porque AuditLog.entity_type/entity_id son
    # genéricos (un mismo log audita cualquier tabla), así que se resuelve
    # en un par de queries en batch en vez de una FK real.
    ids_by_type: dict[str, set[int]] = {"user": set(), "tool": set(), "toolbox": set()}
    for log in logs:
        if log.entity_type in ids_by_type and log.entity_id:
            ids_by_type[log.entity_type].add(log.entity_id)

    labels_by_type: dict[str, dict[int, str]] = {"user": {}, "tool": {}, "toolbox": {}}
    if ids_by_type["user"]:
        rows = (await db.execute(select(User).where(User.id.in_(ids_by_type["user"])))).scalars().all()
        labels_by_type["user"] = {u.id: u.full_name for u in rows}
    if ids_by_type["tool"]:
        rows = (await db.execute(select(Tool).where(Tool.id.in_(ids_by_type["tool"])))).scalars().all()
        labels_by_type["tool"] = {t.id: t.name for t in rows}
    if ids_by_type["toolbox"]:
        rows = (await db.execute(select(Toolbox).where(Toolbox.id.in_(ids_by_type["toolbox"])))).scalars().all()
        labels_by_type["toolbox"] = {tb.id: tb.name for tb in rows}

    for log in logs:
        log.entity_label = labels_by_type.get(log.entity_type, {}).get(log.entity_id)

    return logs


@router.get("/export.zip")
async def export_zip(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("jefe")),
):
    """
    Exporta un paquete ZIP con:
      - inventario.csv   → todas las herramientas con valor en libros
      - prestamos.csv    → historial completo de préstamos
      - qr/             → imágenes PNG de los QR de cada herramienta (si existen)
    Solo accesible para el rol Jefe.
    """
    from app.core.config import settings
    from pathlib import Path
    from app.core.tenant import get_current_tenant

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:

        # ── inventario.csv ────────────────────────────────────────────────
        inv_rows = await _inventory_rows(db)
        inv_buf = io.StringIO()
        inv_writer = csv.DictWriter(inv_buf, fieldnames=_INVENTORY_CSV_COLUMNS)
        inv_writer.writeheader()
        inv_writer.writerows(inv_rows)
        zf.writestr("inventario.csv", inv_buf.getvalue())

        # ── prestamos.csv ─────────────────────────────────────────────────
        loans_stmt = select(Loan).order_by(Loan.loan_date.desc())
        all_loans = (await db.execute(loans_stmt)).scalars().all()
        loan_cols = ["id", "herramienta", "serie", "responsable", "fecha_prestamo",
                     "fecha_devolucion_esperada", "fecha_devolucion_real", "estado", "condicion_devolucion"]
        loan_buf = io.StringIO()
        loan_writer = csv.DictWriter(loan_buf, fieldnames=loan_cols)
        loan_writer.writeheader()
        for loan in all_loans:
            loan_writer.writerow({
                "id": loan.id,
                "herramienta": loan.tool.name if loan.tool else "",
                "serie": loan.tool.serial_number if loan.tool else "",
                "responsable": loan.borrower.full_name if loan.borrower else "",
                "fecha_prestamo": loan.loan_date.date().isoformat(),
                "fecha_devolucion_esperada": loan.due_date.date().isoformat(),
                "fecha_devolucion_real": loan.return_date.date().isoformat() if loan.return_date else "",
                "estado": loan.status.value,
                "condicion_devolucion": loan.return_condition.value if loan.return_condition else "",
            })
        zf.writestr("prestamos.csv", loan_buf.getvalue())

        # ── qr/*.png ──────────────────────────────────────────────────────
        # Los QR se sirven desde uploads/qr/tool_{id}.png
        tenant_id = get_current_tenant()
        uploads_root = Path(settings.UPLOAD_DIR)
        qr_dir = uploads_root / tenant_id / "qr" if tenant_id else uploads_root / "qr"
        if not qr_dir.exists():
            qr_dir = uploads_root / "qr"  # Fallback al directorio global (legacy)
        if qr_dir.exists():
            for qr_file in sorted(qr_dir.glob("tool_*.png")):
                try:
                    zf.write(qr_file, f"qr/{qr_file.name}")
                except Exception:
                    pass

    buf.seek(0)
    today = date.today().isoformat()
    filename = f"panol360_export_{today}.zip"
    return StreamingResponse(
        iter([buf.read()]),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
