"""Fills the areas the core government-housing seeder leaves empty.

Called by seed_government_housing_test.py inside its guarded transaction, so it
never runs without that script's TEST-target checks. Everything is invented:
people, companies, amounts and documents.
"""

from __future__ import annotations

import io
import os
from collections import Counter
from datetime import timedelta
from decimal import Decimal
from types import ModuleType
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

FOOTER = "Sample document - demonstration data. Not a valid order, tax invoice or proof of payment."


def _pdf(title: str, number: str, facts: list[tuple[str, str]], lines: list[tuple[str, str, str, str]], totals: list[tuple[str, str]]) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, title=f"{title} {number}", topMargin=50, bottomMargin=50)
    navy = colors.HexColor("#1e3a5f")
    story: list[Any] = [Paragraph(title, styles["Title"]), Paragraph(f"No. {number}", styles["Heading3"]), Spacer(1, 8)]
    story.append(Table([[k, Paragraph(v, styles["Normal"])] for k, v in facts], colWidths=[110, 360]))
    if lines:
        story.append(Spacer(1, 14))
        rows = [["Description", "Quantity", "Unit price", "Amount"]]
        rows += [[Paragraph(d, styles["Normal"]), q, u, a] for d, q, u, a in lines]
        table = Table(rows, colWidths=[230, 80, 80, 80])
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), navy), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.lightgrey), ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        story.append(table)
    if totals:
        story.append(Spacer(1, 10))
        summary = Table(totals, colWidths=[390, 80])
        summary.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "RIGHT"), ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold")]))
        story.append(summary)

    def footer(canvas: Any, _doc: Any) -> None:
        canvas.setFont("Helvetica-Oblique", 7.5)
        canvas.setFillColor(colors.grey)
        canvas.drawString(50, 28, FOOTER)

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()


def _rand(value: Any) -> str:
    return f"R {float(value or 0):,.2f}".replace(",", " ")


def _qty(value: Any, unit: str = "") -> str:
    return f"{float(value or 0):,.2f}".replace(",", " ") + (f" {unit}" if unit else "")


def seed_documents(db: Session, counts: Counter, b: ModuleType) -> list[dict[str, Any]]:
    """Real, openable PDFs for the newest procurement chains of every project."""
    from app.core.storage import save_upload

    clerk = b.sid("user", b.STAFF[20][1])
    chains = db.execute(text("""
        select * from (
          select po.id po_id, po.po_number, po.po_date, po.subtotal_amount, po.vat_amount, po.total_amount,
                 p.name project, p.location, s.name supplier, mr.id mr_id, mr.request_number, mr.requested_date,
                 q.quote_number, d.id delivery_id, d.delivery_number, d.delivery_date, d.receiver_name, d.driver_name,
                 d.supplier_delivery_note_number, i.id invoice_id, i.invoice_number, i.invoice_date, i.due_date,
                 pay.id payment_id, pay.payment_reference, pay.payment_date, pay.amount_paid,
                 row_number() over (partition by po.project_id, (pay.id is not null) order by po.po_date desc) rn
          from purchase_orders po
          join projects p on p.id = po.project_id join suppliers s on s.id = po.supplier_id
          join material_requests mr on mr.id = po.material_request_id
          left join quotations q on q.id = po.quotation_id
          left join deliveries d on d.purchase_order_id = po.id
          left join invoices i on i.purchase_order_id = po.id
          left join payments pay on pay.invoice_id = i.id) x
        where rn <= 6 order by po_date
    """)).mappings().all()
    items: dict[Any, list[Any]] = {}
    for row in db.execute(text("""
        select poi.purchase_order_id, poi.description, poi.quantity_ordered quantity, poi.unit, poi.rate unit_price, poi.line_total, di.quantity_received
        from purchase_order_items poi left join delivery_items di on di.purchase_order_item_id = poi.id
    """)).mappings():
        items.setdefault(row["purchase_order_id"], []).append(row)

    rows: list[dict[str, Any]] = []
    inbox: list[dict[str, Any]] = []

    def add(entity: str, entity_id: Any, kind: str, name: str, when: Any, content: bytes) -> str:
        stored = save_upload(content, f"attachments/demo/{entity}/{name}", private=True)
        # In a test environment a failed upload silently falls back to local
        # disk, which a hosted backend can never read back.
        if os.getenv("SUPABASE_URL") and not stored.startswith("supabase://"):
            raise RuntimeError("Sample PDF was not stored in Supabase; nothing has been committed.")
        day = when.date() if hasattr(when, "date") else when
        rows.append({
            "id": b.sid("attachment", entity, name), "entity_type": entity, "entity_id": entity_id,
            "attachment_type": kind, "file_name": name, "stored_path": stored, "file_url": stored,
            "file_size_bytes": len(content), "mime_type": "application/pdf", "uploaded_by": clerk,
            "uploaded_at": b.stamp(day, 12), "is_active": True, "caption": None, "uploaded_role": "OFFICE_ADMIN",
        })
        return stored

    for c in chains:
        po_items = items.get(c["po_id"], [])
        priced = [(i["description"], _qty(i["quantity"], i["unit"]), _rand(i["unit_price"]), _rand(i["line_total"])) for i in po_items]
        totals = [("Subtotal", _rand(c["subtotal_amount"])), ("VAT 15%", _rand(c["vat_amount"])), ("Total", _rand(c["total_amount"]))]
        parties = [("Project", c["project"]), ("Supplier", c["supplier"]), ("Deliver to", c["location"])]
        add("MATERIAL_REQUEST", c["mr_id"], "QUOTATION", f"{c['quote_number']}.pdf", c["requested_date"] + timedelta(days=2),
            _pdf("Supplier Quotation", c["quote_number"], parties + [("Request", c["request_number"])], priced, totals))
        add("PURCHASE_ORDER", c["po_id"], "PO_DOCUMENT", f"{c['po_number']}.pdf", c["po_date"],
            _pdf("Purchase Order", c["po_number"], parties + [("Date", f"{c['po_date']:%d %b %Y}"), ("Request", c["request_number"])], priced, totals))
        if c["delivery_id"]:
            received = [(i["description"], _qty(i["quantity_received"], i["unit"]), "", "") for i in po_items]
            add("DELIVERY", c["delivery_id"], "DELIVERY_NOTE", f"{c['delivery_number']}.pdf", c["delivery_date"],
                _pdf("Delivery Note", c["supplier_delivery_note_number"], parties + [
                    ("Order", c["po_number"]), ("Delivered", f"{c['delivery_date']:%d %b %Y}"),
                    ("Driver", c["driver_name"]), ("Received by", c["receiver_name"])], received, []))
        if c["invoice_id"]:
            stored = add("INVOICE", c["invoice_id"], "INVOICE_COPY", f"{c['invoice_number']}.pdf", c["invoice_date"],
                _pdf("Supplier Invoice", c["invoice_number"], parties + [
                    ("Order", c["po_number"]), ("Invoice date", f"{c['invoice_date']:%d %b %Y}"),
                    ("Due", f"{c['due_date']:%d %b %Y}")], priced, totals))
            inbox.append({**c, "stored": stored})
        if c["payment_id"]:
            add("PAYMENT", c["payment_id"], "PROOF", f"{c['payment_reference']}.pdf", c["payment_date"],
                _pdf("Proof of Payment", c["payment_reference"], [
                    ("Paid to", c["supplier"]), ("Invoice", c["invoice_number"]),
                    ("Date", f"{c['payment_date']:%d %b %Y}")], [], [("Amount paid", _rand(c["amount_paid"]))]))
    counts["attachments"] += b.insert_rows(db, "attachments", rows)
    return inbox


def seed_inbox(db: Session, counts: Counter, b: ModuleType, invoices: list[dict[str, Any]]) -> None:
    emails, files = [], []
    newest = sorted(invoices, key=lambda c: c["invoice_date"], reverse=True)[:24]
    for idx, c in enumerate(newest):
        email_id = b.sid("email", c["invoice_number"])
        sent = b.stamp(c["invoice_date"], 7 + idx % 8, idx * 7 % 60)
        local = c["supplier"].split()[0].lower()
        waiting = idx < 5
        emails.append({
            "id": email_id, "message_id": f"<{email_id}@suppliers.invalid>", "from_email": f"accounts.{local}@suppliers.invalid",
            "subject": f"Invoice {c['invoice_number']} for order {c['po_number']}",
            "body_snippet": f"Good day, please find attached our invoice for order {c['po_number']} ({c['project']}). Kind regards, {c['supplier']}",
            "received_at": min(sent, b.NOW), "has_attachments": True,
            "processed_status": "UNPROCESSED" if waiting else "PROCESSED",
            "matched_po_number": c["po_number"], "created_at": min(sent, b.NOW),
        })
        files.append({
            "id": b.sid("email-file", c["invoice_number"]), "incoming_email_id": email_id, "filename": f"{c['invoice_number']}.pdf",
            "file_path": c["stored"], "content_type": "application/pdf",
            "detected_type": "INVOICE", "created_at": min(sent, b.NOW),
        })
    counts["incoming_emails"] += b.insert_rows(db, "incoming_emails", emails)
    counts["incoming_email_attachments"] += b.insert_rows(db, "incoming_email_attachments", files)


def seed_warehouse(db: Session, counts: Counter, b: ModuleType) -> None:
    storeman, admin, qs, buyer = (b.sid("user", b.STAFF[i][1]) for i in (20, 1, 4, 3))
    category = b.sid("item-category", "Stores and Tools")
    b.insert_rows(db, "item_categories", [{"id": category, "name": "Stores and Tools", "description": "Main store consumables and tools", "is_active": True}])
    catalogue = [
        ("Cement 42.5N 50 kg", "bag", "MATERIAL", 1_450, 96), ("Building sand", "m3", "MATERIAL", 210, 385),
        ("19 mm crushed stone", "m3", "MATERIAL", 165, 420), ("Y12 reinforcing bar 6 m", "length", "MATERIAL", 880, 118),
        ("Brickforce 150 mm roll", "roll", "MATERIAL", 640, 42), ("Damp-proof course 150 mm", "roll", "MATERIAL", 220, 68),
        ("Galvanised roof screws", "box", "MATERIAL", 310, 145), ("PVA primer 20 L", "drum", "MATERIAL", 175, 690),
        ("110 mm PVC sewer pipe 6 m", "length", "MATERIAL", 390, 265), ("2.5 mm surfix cable 100 m", "roll", "MATERIAL", 95, 1_320),
        ("Safety helmet", "each", "MATERIAL", 260, 65), ("Reflective vest", "each", "MATERIAL", 340, 48),
        ("Concrete mixer 400 L", "each", "TOOL", 9, 28_500), ("Plate compactor", "each", "TOOL", 7, 19_800),
        ("Angle grinder 230 mm", "each", "TOOL", 22, 2_150), ("Laser level", "each", "TOOL", 6, 7_900),
        ("Generator 6.5 kVA", "each", "TOOL", 8, 14_200), ("Aluminium ladder 6 m", "each", "TOOL", 14, 3_250),
        ("Wheelbarrow", "each", "TOOL", 65, 890), ("Scaffold frame set", "each", "TOOL", 120, 1_480),
    ]
    items, ledger = [], []
    projects = [spec for spec in b.PROJECTS if spec["status"] == "ACTIVE"]
    for idx, (name, unit, kind, quantity, cost) in enumerate(catalogue):
        item_id = b.sid("store-item", idx)
        items.append({
            "id": item_id, "name": name, "normalized_name": name.lower().replace(" ", "_"), "category_id": category,
            "default_unit": unit, "item_type": kind, "default_rate": b.money(cost), "is_active": True,
            "requires_remaining_photo": False, "is_high_risk": False,
        })

        def move(key: str, days: int, kind_: str, reference: str, qty_in: Any, qty_out: Any, note: str,
                 project_id: Any = None, site_id: Any = None) -> None:
            at = min(b.stamp(b.TODAY - timedelta(days=days), 8 + idx % 7), b.NOW)
            ledger.append({
                "id": b.sid("store-move", idx, key), "project_id": project_id, "site_id": site_id, "lot_id": None,
                "item_id": item_id, "boq_item_id": None, "movement_type": kind_, "reference_type": reference,
                "reference_id": None, "quantity_in": Decimal(str(qty_in)), "quantity_out": Decimal(str(qty_out)), "unit": unit,
                "unit_cost": b.money(cost), "movement_date": at, "entered_by": storeman, "notes": note, "created_at": at,
            })

        source = b.SUPPLIERS[idx % 10][1]
        move("open", 120, "DELIVERY_RECEIVED", "MAIN_WAREHOUSE_RECEIVE", quantity, 0, f"Received from supplier: {source}")
        if kind == "MATERIAL":
            move("top-up", 26 - idx, "DELIVERY_RECEIVED", "MAIN_WAREHOUSE_RECEIVE", round(quantity * 0.4), 0, f"Received from supplier: {source}")
        for n in range(3):
            spec = projects[(idx + n) % len(projects)]
            sent = max(1, round(quantity * 0.14))
            days = [48, 21, 1 + idx % 6][n]
            pid, sid_ = b.sid("project", spec["code"]), b.sid("site", spec["code"], "store")
            move(f"out-{n}", days, "TRANSFER_OUT", "site_transfer", 0, sent, f"Dispatched to {spec['name']}")
            move(f"in-{n}", days, "TRANSFER_IN", "site_transfer", sent, 0, "Received from main warehouse", pid, sid_)
        if idx % 6 == 1:
            move("damaged", 9, "ADJUSTMENT_SUBTRACT", "main_warehouse", 0, 1, "Damaged in store - written off")
    counts["items"] += b.insert_rows(db, "items", items)
    counts["stock_ledger"] += b.insert_rows(db, "stock_ledger", ledger)

    # Project-to-project transfers: one waiting on votes, others decided. Executed
    # ones have matching stock movements between the two project warehouses.
    requests, votes, moves = [], [], []
    held = db.execute(text("""
        select s.project_id, s.item_id, i.default_unit unit, i.name, sum(quantity_in - quantity_out) held
        from stock_ledger s join items i on i.id = s.item_id
        where site_id is null and lot_id is null and project_id is not null
        group by 1, 2, 3, 4 having sum(quantity_in - quantity_out) > 20 order by 5 desc, 4 limit 40
    """)).mappings().all()
    reasons = ["Short on site while the supplier back-order is outstanding", "Surplus after design change", "Slab pour brought forward",
               "Consolidating slow-moving stock", "Roofing team relocated", "Balance needed to finish Block 2"]
    for idx, row in enumerate(held[::7][:6]):
        target = next(s for s in projects[idx % len(projects):] + projects if b.sid("project", s["code"]) != row["project_id"])
        target_id, request_id = b.sid("project", target["code"]), b.sid("transfer", idx)
        status = ["PENDING", "EXECUTED", "PENDING", "EXECUTED", "REJECTED", "EXECUTED"][idx]
        asked = min(b.stamp(b.TODAY - timedelta(days=2 + idx * 4), 9), b.NOW)
        done = asked + timedelta(days=1)
        quantity = Decimal(int(row["held"] / 5) or 1)
        requests.append({
            "id": request_id, "from_project_id": row["project_id"], "to_project_id": target_id, "item_id": row["item_id"],
            "quantity": quantity, "unit": row["unit"], "reason": reasons[idx], "status": status, "requested_by": buyer,
            "requested_at": asked, "executed_at": done if status == "EXECUTED" else None,
            "executed_by": admin if status == "EXECUTED" else None,
            "rejection_reason": "Stock is already allocated to Block 3" if status == "REJECTED" else None,
            "created_at": asked, "updated_at": done,
        })
        for n, voter in enumerate((admin, qs, buyer)[: 3 if status == "EXECUTED" else 1 if status == "PENDING" else 0]):
            votes.append({"id": b.sid("transfer-vote", idx, n), "transfer_request_id": request_id, "voted_by": voter,
                          "voted_at": asked + timedelta(hours=2 + n), "is_override": False, "notes": None})
        if status == "EXECUTED":
            for kind_, pid, qin, qout in (("TRANSFER_OUT", row["project_id"], 0, quantity), ("TRANSFER_IN", target_id, quantity, 0)):
                moves.append({
                    "id": b.sid("transfer-move", idx, kind_), "project_id": pid, "site_id": None, "lot_id": None,
                    "item_id": row["item_id"], "boq_item_id": None, "movement_type": kind_, "reference_type": "warehouse_transfer",
                    "reference_id": request_id, "quantity_in": Decimal(qin), "quantity_out": Decimal(qout), "unit": row["unit"],
                    "unit_cost": None, "movement_date": done, "entered_by": admin, "notes": reasons[idx], "created_at": done,
                })
    counts["warehouse_transfer_requests"] += b.insert_rows(db, "warehouse_transfer_requests", requests)
    counts["warehouse_transfer_votes"] += b.insert_rows(db, "warehouse_transfer_votes", votes)
    counts["stock_ledger"] += b.insert_rows(db, "stock_ledger", moves)


def seed_workshop(db: Session, counts: Counter, b: ModuleType) -> None:
    owner, admin, finance, buyer, qs = (b.sid("user", b.STAFF[i][1]) for i in (0, 1, 2, 3, 4))
    voters = (admin, qs, buyer)
    parts = {
        "Filters": [("Oil filter - Hilux", "each", 185, 24), ("Air filter - FTR 850", "each", 640, 9), ("Fuel filter - 320 Excavator", "each", 890, 6)],
        "Tyres": [("265/65 R17 all-terrain", "each", 2_850, 12), ("11R22.5 drive tyre", "each", 5_400, 8), ("16.9-28 TLB rear tyre", "each", 11_800, 3)],
        "Oils and Lubricants": [("15W-40 engine oil 20 L", "drum", 1_480, 18), ("Hydraulic oil 68 20 L", "drum", 1_260, 14), ("EP2 grease 15 kg", "pail", 1_120, 7)],
        "Brakes": [("Brake pad set - Hilux", "set", 1_150, 10), ("Brake drum - FTR 850", "each", 3_650, 4)],
        "Batteries and Electrical": [("Battery 652 12 V", "each", 2_050, 11), ("Alternator - 315SL", "each", 6_900, 2)],
        "Hydraulics": [("Hydraulic hose assembly", "each", 1_780, 15), ("Bucket cylinder seal kit", "kit", 2_340, 5)],
    }
    categories, items, stock, links, flat = [], [], [], [], []
    suppliers = [b.sid("supplier", code) for code in ("TST-HDW", "TST-PLT", "TST-TRN")]
    names = {b.sid("supplier", code): name for code, name, _ in b.SUPPLIERS}
    for cidx, (category, entries) in enumerate(parts.items()):
        category_id = b.sid("ws-category", category)
        categories.append({"id": category_id, "name": category, "description": f"{category} for site vehicles and plant"})
        for n in range(2):
            links.append({"id": b.sid("ws-link", category, n), "category_id": category_id, "supplier_id": suppliers[(cidx + n) % 3], "is_preferred": n == 0})
        for n, (name, unit, cost, quantity) in enumerate(entries):
            item_id = b.sid("ws-item", name)
            flat.append((item_id, name, cost))
            items.append({"id": item_id, "category_id": category_id, "name": name, "part_number": f"WP-{cidx + 1}{n + 1:02d}", "unit": unit,
                          "description": None, "reorder_level": Decimal(4), "is_active": True})
            stock.append({"id": b.sid("ws-stock", name), "item_id": item_id, "quantity_on_hand": Decimal(quantity), "last_updated": b.NOW - timedelta(days=n + 1)})

    mrs, lines, approvals, quotes, quote_votes, orders, invoices, notes, issues = ([] for _ in range(9))
    reasons = ["Scheduled 10 000 km service", "Tyres below legal tread depth", "Hydraulic leak on boom", "Brakes grinding under load",
               "Battery not holding charge", "Annual inspection preparation"]
    for idx in range(24):
        pidx, vidx, days = idx % 7, (idx * 3) % 4, 3 + idx * 6
        spec, asked = b.PROJECTS[pidx], b.stamp(b.TODAY - timedelta(days=3 + idx * 6), 8)
        status = "DRAFT" if idx == 0 else "SUBMITTED" if idx < 4 else "REJECTED" if idx in (9, 17) else "APPROVED"
        mr_id, vehicle_id = b.sid("ws-mr", idx), b.sid("vehicle", spec["code"], vidx)
        item_id, item_name, cost = flat[(idx * 4) % len(flat)]
        quantity = 1 + idx % 4
        approved = status == "APPROVED"
        mrs.append({
            "id": mr_id, "mr_number": f"WMR-{b.TODAY.year}-{24 - idx:03d}", "site_id": b.sid("site", spec["code"], "main"), "vehicle_id": vehicle_id,
            "reason": reasons[idx % 6], "status": status, "priority": ["NORMAL", "HIGH", "URGENT", "LOW"][idx % 4],
            "needed_by_date": (asked + timedelta(days=7)).date(), "requested_by": b.sid("user", b.STAFF[13 + pidx][1]),
            "approved_by": admin if approved else None, "approved_at": asked + timedelta(days=1) if approved else None,
            "rejection_reason": "Vehicle is due for replacement" if status == "REJECTED" else None, "created_at": asked, "updated_at": asked + timedelta(days=1),
        })
        lines.append({"id": b.sid("ws-line", idx), "workshop_mr_id": mr_id, "item_id": item_id, "quantity_requested": Decimal(quantity),
                      "quantity_approved": Decimal(quantity) if approved else None, "preferred_supplier_id": suppliers[idx % 3], "remarks": None})
        for n, voter in enumerate(voters[: 3 if approved else 1 if status == "SUBMITTED" and idx > 1 else 0]):
            approvals.append({"id": b.sid("ws-approval", idx, n), "mr_id": mr_id, "approved_by": voter, "approved_at": asked + timedelta(hours=3 + n), "is_override": False, "notes": None})
        if not approved:
            continue
        waiting = idx == 4
        for n in range(2):
            supplier_id, quote_id = suppliers[(idx + n) % 3], b.sid("ws-quote", idx, n)
            total = b.money(cost * quantity * (1 + n * 0.08))
            quotes.append({
                "id": quote_id, "workshop_mr_id": mr_id, "supplier_id": supplier_id, "supplier_name": names[supplier_id], "total_amount": total, "currency": "ZAR",
                "status": "PENDING" if waiting else "REJECTED" if n else "APPROVED", "rejection_reason": "Higher price" if n and not waiting else None,
                "submitted_at": asked + timedelta(days=2), "created_by": buyer, "created_at": asked + timedelta(days=2), "updated_at": asked + timedelta(days=3),
            })
            if n or waiting:
                continue
            for v, voter in enumerate(voters):
                quote_votes.append({"id": b.sid("ws-quote-vote", idx, v), "quote_id": quote_id, "approved_by": voter, "approved_at": asked + timedelta(days=3, hours=v), "is_override": False, "notes": None})
            po_id = b.sid("ws-po", idx)
            orders.append({"id": po_id, "workshop_mr_id": mr_id, "quote_id": quote_id, "po_number": f"WPO-{b.TODAY.year}-{24 - idx:03d}", "supplier_id": supplier_id,
                           "supplier_name": names[supplier_id], "total_amount": total, "currency": "ZAR", "status": "SENT", "sent_at": asked + timedelta(days=4),
                           "sent_by": buyer, "created_by": buyer, "created_at": asked + timedelta(days=4), "updated_at": asked + timedelta(days=4)})
            if days < 40:
                continue
            day = (asked + timedelta(days=8)).date()
            notes.append({"id": b.sid("ws-note", idx), "workshop_mr_id": mr_id, "po_id": po_id, "delivery_number": f"WDN-{idx + 101}", "delivery_date": day, "received_by_name": b.STAFF[13 + pidx][0], "created_by": buyer})
            invoices.append({"id": b.sid("ws-invoice", idx), "workshop_mr_id": mr_id, "po_id": po_id, "invoice_number": f"WINV-{idx + 501}", "supplier_id": supplier_id,
                             "supplier_name": names[supplier_id], "total_amount": total, "currency": "ZAR", "invoice_date": day, "created_by": finance})
            at = asked + timedelta(days=9)
            issues.append({"id": b.sid("ws-issue", idx), "item_id": item_id, "vehicle_id": vehicle_id, "workshop_mr_id": mr_id, "quantity_issued": Decimal(quantity),
                           "issued_by": admin, "issued_at": at, "notes": f"Fitted: {reasons[idx % 6].lower()}", "created_at": at, "updated_at": at})
    for table, rows in [("workshop_categories", categories), ("workshop_items", items), ("workshop_stock", stock), ("workshop_supplier_links", links),
                        ("workshop_mrs", mrs), ("workshop_mr_lines", lines), ("workshop_mr_approvals", approvals), ("workshop_quotes", quotes),
                        ("workshop_quote_approvals", quote_votes), ("workshop_purchase_orders", orders), ("workshop_invoices", invoices),
                        ("workshop_delivery_notes", notes), ("workshop_issuances", issues)]:
        counts[table] += b.insert_rows(db, table, rows)

    jobs, payments = [], []
    work = [("Hydraulic pump overhaul", 28_400), ("Clutch replacement", 14_900), ("Radiator repair", 6_750), ("Track tensioner replacement", 19_300),
            ("Suspension bushes and alignment", 8_200), ("Starter motor replacement", 5_600), ("Boom cylinder reseal", 12_700)]
    mechanics = ["Khumbula Diesel Workshop", "Roadside Auto Electrical", "Isando Plant Repairs"]
    for idx in range(21):
        spec, (title, amount) = b.PROJECTS[idx % 7], work[(idx * 2) % 7]
        opened = b.TODAY - timedelta(days=4 + idx * 9)
        is_open, invoiced = idx < 5, idx >= 3
        stage = 0 if idx < 2 else 3
        at = b.stamp(opened, 10)
        billed = b.money(amount * (1.04 if idx % 4 == 1 else 1))
        jobs.append({
            "id": b.sid("repair", idx), "vehicle_id": b.sid("vehicle", spec["code"], (idx * 3 + 1) % 4), "title": title, "description": "Reported by operator during pre-start check",
            "status": "OPEN" if idx < 2 else "IN_PROGRESS" if is_open else "CLOSED", "workshop_name": mechanics[idx % 3], "date_opened": opened,
            "date_closed": None if is_open else opened + timedelta(days=6), "quote_amount": b.money(amount), "invoice_amount": billed if invoiced else None,
            "approval_stage": stage, "approval_1_by": admin if stage else None, "approval_1_at": at if stage else None,
            "approval_2_by": buyer if stage else None, "approval_2_at": at + timedelta(hours=2) if stage else None,
            "approval_3_by": owner if stage else None, "approval_3_at": at + timedelta(hours=5) if stage else None,
            "created_by": admin, "created_at": at, "updated_at": at,
        })
        if idx >= 5:
            day = opened + timedelta(days=9)
            payments.append({
                "id": b.sid("mechanic-pay", idx), "repair_job_id": b.sid("repair", idx), "mechanic_name": mechanics[idx % 3],
                "amount": b.money(billed / 2) if idx in (6, 8) else billed, "payment_date": day, "payment_method": "EFT", "payment_reference": f"MEC-{idx + 2001}",
                "recorded_by": finance, "created_at": b.stamp(day), "updated_at": b.stamp(day),
            })
    counts["repair_jobs"] += b.insert_rows(db, "repair_jobs", jobs)
    counts["mechanic_payments"] += b.insert_rows(db, "mechanic_payments", payments)


def seed_external_purchases(db: Session, counts: Counter, b: ModuleType) -> None:
    """Material bought outside the order process, waiting to be matched."""
    finance = b.sid("user", b.STAFF[2][1])
    deliveries, delivery_items, invoices, lines, links = [], [], [], [], []
    for pidx, spec in enumerate(b.PROJECTS):
        for n in range(3):
            item_idx, code = [(3, "TST-CEM"), (7, "TST-BRK"), (15, "TST-PNT")][n]
            _, name, unit, per_unit, rate = b.BOQ_ITEMS[item_idx]
            day = b.TODAY - timedelta(days=5 + pidx + n * 6)
            qty = b.money(per_unit * (2 + n))
            net = b.money(qty * b.money(rate))
            vat = b.money(net * Decimal("0.15"))
            suffix = f"{spec['code'].split('-', 1)[1]}-X{n + 1}"
            delivery_id, invoice_id = b.sid("ext-delivery", pidx, n), b.sid("ext-invoice", pidx, n)
            common = {"project_id": b.sid("project", spec["code"]), "site_id": b.sid("site", spec["code"], "main"), "supplier_id": b.sid("supplier", code)}
            deliveries.append({**common, "id": delivery_id, "delivery_number": f"DEL-{suffix}", "purchase_order_id": None,
                "received_by_user_id": b.sid("user", b.STAFF[20 + pidx][1]), "delivery_date": b.stamp(day, 11), "supplier_delivery_note_number": f"SDN-9{pidx}{n}",
                "delivery_status": "RECEIVED", "receiver_name": b.STAFF[20 + pidx][0], "driver_name": b.DRIVERS[(pidx + n) % len(b.DRIVERS)],
                "comments": "Collected urgently - no order raised", "is_active": True, "created_at": b.stamp(day, 11)})
            delivery_items.append({"id": b.sid("ext-delivery-item", pidx, n), "delivery_id": delivery_id, "item_id": b.sid("item", item_idx),
                "description": name, "quantity_expected": qty, "quantity_received": qty, "unit": unit, "created_at": b.stamp(day, 11)})
            invoices.append({**common, "id": invoice_id, "invoice_number": f"INV-{suffix}", "purchase_order_id": None, "invoice_date": day + timedelta(days=2),
                "due_date": day + timedelta(days=32), "subtotal_amount": net, "vat_amount": vat, "total_amount": net + vat, "status": "RECEIVED",
                "captured_by": finance, "captured_at": b.stamp(day + timedelta(days=2)), "vat_rate_used": b.money(15), "is_active": True,
                "created_at": b.stamp(day + timedelta(days=2))})
            lines.append({"id": b.sid("ext-line", pidx, n), "invoice_id": invoice_id, "line_number": 1, "description": name, "item_id": b.sid("item", item_idx),
                "quantity": qty, "unit": unit, "unit_price_excl_vat": b.money(rate), "vat_treatment": "STANDARD", "vat_rate": b.money(15), "vat_amount": vat,
                "line_total_excl_vat": net, "line_total_incl_vat": net + vat, "line_type": "MATERIAL", "project_id": common["project_id"], "source": "MANUAL",
                "created_by": finance, "created_at": b.stamp(day + timedelta(days=2))})
            if n < 2:
                links.append({"id": b.sid("ext-link", pidx, n), "project_id": common["project_id"], "invoice_id": invoice_id, "delivery_id": delivery_id,
                    "status": "PROPOSED", "confidence": Decimal("0.93") - Decimal(n) * Decimal("0.11"), "method": "scored", "created_by": finance,
                    "created_at": b.stamp(day + timedelta(days=2))})
    for table, rows in [("deliveries", deliveries), ("delivery_items", delivery_items), ("invoices", invoices), ("invoice_items", lines), ("invoice_delivery_links", links)]:
        counts[table] += b.insert_rows(db, table, rows)


def seed_open_fuel_orders(db: Session, counts: Counter, b: ModuleType) -> None:
    rows = []
    buyer = b.sid("user", b.STAFF[3][1])
    for pidx, spec in enumerate(b.PROJECTS):
        if spec["status"] != "ACTIVE":
            continue
        status = ["SUBMITTED", "APPROVED", "ORDERED"][pidx % 3]
        asked = b.TODAY - timedelta(days=2 + pidx % 3)
        rows.append({
            "id": b.sid("open-fuel-order", pidx), "order_number": f"FO-{spec['code'].split('-', 1)[1]}-NEW", "project_id": b.sid("project", spec["code"]),
            "site_id": b.sid("site", spec["code"], "store"), "fuel_type_id": b.sid("fuel-type", "DIESEL"), "supplier_id": b.sid("supplier", "TST-FUL"),
            "storage_location_id": b.sid("fuel-storage", spec["code"]), "requested_by": b.sid("user", b.STAFF[13 + pidx][1]), "request_date": asked,
            "requested_litres": Decimal(4_000 + pidx * 250), "expected_delivery_date": b.TODAY + timedelta(days=3 + pidx % 3), "delivery_location": spec["location"],
            "purpose": "Plant, fleet and generator operations", "status": status, "submitted_at": b.stamp(asked),
            "approved_by": buyer if status != "SUBMITTED" else None, "approved_at": b.stamp(asked + timedelta(days=1)) if status != "SUBMITTED" else None,
            "ordered_at": b.stamp(asked + timedelta(days=1), 12) if status == "ORDERED" else None, "intended_use": "SITE_OPERATIONS", "destination_type": "STORAGE",
            "feasibility_status": "FEASIBLE", "created_at": b.stamp(asked), "updated_at": b.stamp(asked),
        })
    counts["fuel_orders"] += b.insert_rows(db, "fuel_orders", rows)


def seed_activity(db: Session, counts: Counter, b: ModuleType) -> None:
    """Audit trail and alerts derived from the records above, so they agree."""
    sources = [
        ("MATERIAL_REQUEST", "CREATE", "requested_by", "created_at", "material_requests", "request_number", "Material request raised"),
        ("MATERIAL_REQUEST", "APPROVE", "approved_by", "approved_at", "material_requests", "request_number", "Material request approved"),
        ("DELIVERY", "CREATE", "received_by_user_id", "delivery_date", "deliveries", "delivery_number", "Delivery received on site"),
        ("INVOICE", "CREATE", "captured_by", "captured_at", "invoices", "invoice_number", "Supplier invoice captured"),
        ("PAYMENT", "CREATE", "captured_by", "created_at", "payments", "payment_reference", "Payment recorded"),
        ("JOB_CARD", "CREATE", "submitted_by", "submitted_at", "job_cards", "job_card_number", "Job card submitted"),
        ("FUEL_ISSUE", "ISSUE", "issued_by", "issued_at", "fuel_issues", "issue_number", "Fuel issued"),
    ]
    rows = []
    for entity, action, actor, when, table, number, note in sources:
        for r in db.execute(text(f"select id, {actor} actor, {when} at, {number} num from {table} where {when} is not null and {when} > :since order by {when} desc limit 160"),
                            {"since": b.NOW - timedelta(days=90)}).mappings():
            rows.append({"id": b.sid("audit", entity, action, r["id"]), "actor_id": r["actor"], "action": action, "entity_type": entity, "entity_id": r["id"],
                         "before_value": None, "after_value": {"reference": r["num"]}, "notes": f"{note}: {r['num']}", "ip_address": "192.0.2.10", "created_at": min(r["at"], b.NOW)})
    counts["audit_events"] += b.insert_rows(db, "audit_events", rows)

    alerts = []
    owner = b.sid("user", b.STAFF[0][1])
    for r in db.execute(text("""
        select i.id, i.project_id, i.site_id, i.invoice_number, i.due_date, i.total_amount, s.name supplier from invoices i
        join suppliers s on s.id = i.supplier_id where i.status in ('MATCHED','PARTIALLY_PAID') and i.due_date <= :soon order by i.due_date desc limit 6
    """), {"soon": b.TODAY + timedelta(days=5)}).mappings():
        late = r["due_date"] < b.TODAY
        alerts.append((r, "OVERDUE_PAYMENT" if late else "PAYMENT_DUE", "HIGH" if late else "MEDIUM", "INVOICE",
                       f"Invoice {r['invoice_number']} {'is overdue' if late else 'is due soon'}", f"{r['supplier']}: {_rand(r['total_amount'])}, due {r['due_date']:%d %b %Y}."))
    for r in db.execute(text("""
        select d.id, d.project_id, d.site_id, d.delivery_number, s.name supplier from deliveries d join suppliers s on s.id = d.supplier_id
        where d.delivery_status = 'PARTIALLY_RECEIVED' order by d.delivery_date desc limit 5
    """)).mappings():
        alerts.append((r, "DELIVERY_DISCREPANCY", "HIGH", "DELIVERY", f"Short delivery on {r['delivery_number']}", f"{r['supplier']} delivered less than ordered. Balance requested."))
    counts["system_alerts"] += b.insert_rows(db, "system_alerts", [{
        "id": b.sid("live-alert", r["id"]), "project_id": r["project_id"], "site_id": r["site_id"], "reference_type": ref, "reference_id": r["id"],
        "alert_type": kind, "severity": severity, "title": title, "message": message, "status": "OPEN", "target_role": "OWNER", "target_user_id": owner,
        "notification_channel": "in_app", "created_at": b.NOW - timedelta(hours=3 + n * 7),
    } for n, (r, kind, severity, ref, title, message) in enumerate(alerts)])


def seed_showcase(db: Session, ctx: dict[str, Any], counts: Counter, base: ModuleType) -> None:
    seed_external_purchases(db, counts, base)
    seed_warehouse(db, counts, base)
    seed_workshop(db, counts, base)
    seed_open_fuel_orders(db, counts, base)
    # Uploading several hundred files is slow against remote storage; allow a data-only run.
    if os.getenv("HMH_TEST_SEED_DOCUMENTS", "true").lower() != "false":
        seed_inbox(db, counts, base, seed_documents(db, counts, base))
    seed_activity(db, counts, base)
