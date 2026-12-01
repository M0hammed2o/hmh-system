"""Schemas for invoice-to-delivery reconciliation — migration 0083."""

import uuid
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field


class AllocationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    delivery_item_id: uuid.UUID
    # Null means this allocation is against the invoice as a whole, which is
    # the only thing migration 0083 could express and is still the right
    # record for a historical invoice with no lines.
    invoice_item_id: Optional[uuid.UUID] = None
    allocated_quantity: Optional[float] = None
    allocated_amount: Optional[float] = None
    notes: Optional[str] = None


class InvoiceDeliveryLinkRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    invoice_id: uuid.UUID
    delivery_id: uuid.UUID
    status: str
    # NULL on a link made by hand — there is no model behind a human
    # decision, and the screen shows "linked by hand" rather than a score.
    confidence: Optional[float] = None
    method: str
    rationale: Optional[dict[str, Any]] = None
    decided_at: Optional[datetime] = None
    created_at: datetime
    allocations: list[AllocationRead] = Field(default_factory=list)

    # Filled by the route so a reviewer can read the proposal without
    # fetching both documents separately.
    invoice_number: Optional[str] = None
    invoice_total: Optional[float] = None
    invoice_date: Optional[str] = None
    delivery_reference: Optional[str] = None
    delivery_date: Optional[str] = None
    supplier_name: Optional[str] = None


class ManualLinkCreate(BaseModel):
    invoice_id: uuid.UUID
    delivery_id: uuid.UUID


class LinkReject(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=500)


class AllocationWrite(BaseModel):
    """
    One delivered line and how much of it this invoice covers.

    Both figures are optional, and the service refuses a line carrying
    neither: a reconciler often knows the quantity without a clean money
    split, or the money without the quantity, but an allocation that says
    nothing would still count as a line that had been dealt with.
    """

    delivery_item_id: uuid.UUID
    # Set it for line-to-line reconciliation, and both sides are checked for
    # over-allocation. Leave it out to allocate the invoice as a whole
    # against the delivered line, which is what a header-only invoice can
    # support.
    invoice_item_id: Optional[uuid.UUID] = None
    allocated_quantity: Optional[float] = Field(default=None, gt=0)
    allocated_amount: Optional[float] = Field(default=None, ge=0)
    notes: Optional[str] = Field(default=None, max_length=500)


class AllocationSet(BaseModel):
    """
    The complete allocation state for a link.

    Replaces rather than merges, so a line left out is a line deliberately
    removed; merging would leave no way to express "clear this allocation".
    """

    allocations: list[AllocationWrite] = Field(default_factory=list)


class ProposeRequest(BaseModel):
    limit: int = Field(default=10, ge=1, le=50)
    # Off by default. Confirming a financial relationship without a person
    # looking is only ever safe when the documents name each other, and even
    # then the caller has to ask for it.
    auto_confirm_explicit: bool = False
