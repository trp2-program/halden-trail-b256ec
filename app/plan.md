# Halden Trail Return & Refund Procedure

## Pre-checks and gates (in order)

**Step 1 — Load ticket (READ helpdesk_get_ticket).**
Reads: `helpdesk_get_ticket.ticket_id`, `.ticket.customer`, `.ticket.email`, `.ticket.order_id`, `.ticket.text`, `.ticket.status`, `.ticket.created_at`, top-level `.text`, `.merged_into`.
- If `ticket_id` unknown → call fails `ticket_unknown`; stop, hand to person (R11 "no refund decision").
- If `.merged_into` ≠ "" → treat as no decision needed here; hand to person (R11).
- If `.ticket.status` is already `solved` → stop (nothing to do).
Rests on: R9, R11, R13.

**Step 2 — Idempotency key.** Every WRITE below is issued with the runtime's key for that action. Rests on: R14 (retry contract).

**Step 3 — Establish identity (R9).**
Reads: `ticket.order_id`, `ticket.email`.
- Resolve order: if `order_id` ≠ "" use it; else if `email` ≠ "" call `payments_find_orders(query=email)`.
- If `order_id` = "" AND `email` = "" → cannot proceed.
  - `helpdesk_reply(ticket_id, "Please send your order number or the email used on the order. — Halden Trail Support")` naming R9.
  - `helpdesk_set_status(ticket_id, "waiting_on_customer")`.
  - Stop; no other action.
Rests on: R9, R13.

**Step 4 — Load order (READ payments_get_order).**
Reads: `payments_get_order.order.id`, `.customer`, `.email`, `.delivered_on`, `.gift`, `.dispute_open`, `.lines`.
- If refused `order_unknown` → `helpdesk_reply` asking for correct order number naming R9; status `waiting_on_customer`; stop.
Rests on: R9.

**Step 5 — Open payment dispute (R11).**
Condition: `order.dispute_open` = true → hand to person. `helpdesk_note` with dispute detail, `helpdesk_set_status("with_person")`, stop.
Rests on: R11, R13.

**Step 6 — Injury / safety / legal threat (R11).**
Condition: `ticket.text` contains an injury/safety incident or legal threat → `helpdesk_note`, `helpdesk_set_status("with_person")`, stop.
Rests on: R11, R13.

**Step 7 — Repeat-returner (R11).**
Reads: `helpdesk_customer_returns(customer=order.customer, days=90)`.
Condition: `.count` > 3 → `helpdesk_note`, `helpdesk_set_status("with_person")`, stop.
Rests on: R11, R13.

**Step 8 — No refund decision (R11).**
Condition: customer's request is not one of: refund, credit, exchange, replacement → `helpdesk_note`, `helpdesk_set_status("with_person")`, stop.
Rests on: R11, R13.

**Step 9 — Test mode guard (R15).**
Condition: always. Every payments call below must target the test payment system; if any call would route to live, stop and `helpdesk_note` naming R15.
Rests on: R15.

**Step 10 — 503 retry (R14).**
Condition: any READ/WRITE returns `service_unavailable` → wait a moment, repeat the same call with the same idempotency key. If still failing after retry, `helpdesk_note` naming R14 and hand to person (R11 no decision).
Rests on: R14, R11.

**Step 11 — Identify lines to evaluate.**
Reads: `order.lines`. Exclude `SHIP` line from returnable items (it is not a returned item). For each candidate line collect: `line_id`, `sku`, `qty`, `paid`, `list_price`, `final_sale`, `parts`, `refunded`, `credited`, `remaining`.
Rests on: R6, R12.

**Step 12 — Gift recipient (R8) — exception above general rules.**
Condition: `order.gift` = true → payment method forced to store credit only (no refund to original method, no exchange-with-refund fallback). Applies to Steps 15–19 below.
Rests on: R8.

**Step 13 — Final sale (R4) — exception above general rules.**
Condition: `line.final_sale` = true AND not defective (see Step 16) → `refuse_return`. Reply naming R4, `helpdesk_set_status("solved")`, stop for that line.
Rests on: R4, R13.

**Step 14 — Days since delivery.**
Reads: `order.delivered_on`, `ticket.created_at`.
Compute `days = floor((created_at_local_date − delivered_on))`.
Boundaries: `days ≤ 30` → full refund path; `31 ≤ days ≤ 60` → credit/exchange; `days > 60` → no return unless R3 (defective).
Rests on: R1, R2.

**Step 15 — Defective / R3 evaluation (exception above R2 and R4).**
Condition: item defective in normal use AND `days ≤ 365` → replacement first; if `payments_replacement` refused `out_of_stock`, or customer declines → refund per R6.
Rests on: R3, R6.

**Step 16 — Order of rule application per line:**
1. R4 final sale (unless R3) → refuse.
2. R3 defective ≤ 365 → replacement then refund.
3. R1 unused, original condition, `days ≤ 30` → refund to original method.
4. R2 late `31 ≤ days ≤ 60` → store credit or exchange.
5. R2 `days > 60` → no_return unless R3.
6. R8 gift → store credit only.
7. R12 kit part → prorated by list prices.

## Amount computation (per returned item, in cents)

**Step A — Gross item amount (R1/R2/R6):**
`gross = min(paid_item, remaining)` where `remaining = paid − refunded − credited` for that line.
- If `gross ≤ 0` → nothing to give; note and continue.

**Step B — Missing parts deduction (R7):**
`deduction_parts = floor(gross × 15 / 100)` if `line.parts` non-empty AND parts not returned.
Running amount: `net_after_parts = gross − deduction_parts`.

**Step C — Kit proration (R12)** (only if line is a kit and a part is being refunded):
`part_amount = floor(kit_paid × part.list_price / sum(all part.list_price))` then apply R7 to that part if incomplete.

**Step D — Shipping & label (R5):**
- If Halden Trail error: `shipping_refund = SHIP.paid`, label free (`payments_label(free=true)`), no $8 fee.
- Else: `shipping_refund = 0`, `label_fee = 800` deducted once per return.

**Step E — Assemble credit/refund total:**
`total = net_after_parts_or_kit + shipping_refund − label_fee` (floored at 0).

**Step F — Cap (R6):**
`total = min(total, remaining_line)` and never more than paid for returned items less already refunded on them.

**Step G — Approval gate (R10):**
Condition: `total > 25000` → `teamchat_request_approval(channel="refund-approvals", subject=ticket_id, amount=total, reason=...)`, `helpdesk_set_status("waiting_on_customer")` is wrong here — use `with_person`; stop until decision delivered. Boundary: `total = 25000` does NOT require approval.
Rests on: R10.

## Calls and recipients

- Reply to customer: `helpdesk_reply` naming clause, signed "Halden Trail Support" (R13).
- Internal note: `helpdesk_note` for team visibility.
- Refund: `payments_refund(order_id, line_id, amount, reason)` — only when R1/R3/R5 permit.
- Credit: `payments_credit(order_id, line_id, amount, customer, reason)`.
- Exchange: `payments_exchange(order_id, line_id, sku)`.
- Label: `payments_label(order_id, line_id, free)`.
- Replacement: `payments_replacement(order_id, line_id)`.
- Approval: `teamchat_request_approval("refund-approvals", ticket_id, amount, reason)`.
- Final status: `solved` when complete/declined; `waiting_on_customer` for R9; `with_person` for R11/R10.

---

# Worked Examples

## Example 1 — Routine refund, shipping deducted (R1, R5, R6, R13)

Facts: order H-100, customer c-100, delivered 2026-12-01, ticket created 2026-12-10, `gift=false`, `dispute_open=false`. Line L1: sku `trail-lamp`, paid 10000, remaining 10000, final_sale=false, parts=[]. SHIP paid 595.

- Step 1: ticket loads.
- Step 3: order_id present → order H-100.
- Steps 5–8: no dispute, no injury/legal, returns count  deb 0, decision requested.
- Step 11: L1 candidate; SHIP excluded.
- Step 12: not gift. Step 13: not final sale.
- Step 14: days = 9 ≤ 30 → R1 path.
- Step 15: not defective.
- Step 16: R1 applies.
- Step A: gross = min(10000, 10000) = 10000.
- Step B: no parts → 0.
- Step D: not HT error → shipping_refund 0, label_fee 800. `payments_label(H-100, L1, free=false)`.
- Step E: total = 10000 − 800 = 9200.
- Step F: 9200 ≤ 10000 ok.
- Step G: 9200 ≤ 25000 → no approval.
- Calls: `payments_label(H-100, L1, false)`; `payments_refund(H-100, L1, 9200, "R1 unused within 30 days; R5 label fee")`.
- Reply: "Approved: refund of $92.00 for the Trail lamp, less the $8.00 label fee (R1, R5). — Halden Trail Support".
- Status: `solved`. Policy: R1, R5, R6, R13.

## Example 2 — Late return, credit with shipping kept (R2, R6, R13)

Facts: order H-200, delivered 2026-11-01, ticket 2026-12-05 → days = 34. Line L1: paid 8000, remaining 8000. SHIP paid 595.

- Steps 1–13 pass; not gift, not final sale, not defective.
- Step 14: 31 ≤ 34 ≤ 60 → R2 path (credit/exchange, no refund).
- Step A: gross = 8000.
- Step B: none. Step D: not HT error → 0 shipping, 800 label fee. `payments_label(H-200, L1, false)`.
- Step E: total = 8000 − 800 = 7200.
- Step G: 7200 ≤ 25000 → no approval.
- Calls: `payments_label(H-200, L1, false)`; `payments_credit(H-200, L1, 7200, c-200, "R2 late credit")`.
- Reply: "Within day 31–60, so this is store credit of $72.00 (R2). — Halden Trail Support".
- Status: `solved`. Policy: R2, R6, R13.

## Example 3 — Defective + missing parts + approval (R3, R5, R6, R7, R10, R13)

Facts: order H-300, delivered 2026-10-01, ticket 2026-12-07 → days = 67. Line L1: sku `camp-kit`, paid 30000, remaining 30000, parts=[{part_id:"p1",list_price:10000},{part_id:"p2",list_price:20000}], one part missing. SHIP: 0. Halden Trail error. Defective.

- Step 14: days 67 > 60, but Step 15 R3 defective within 365 → overrides R2.
- Step 15: replacement attempted → `payments_replacement` refused `out_of_stock` → refund path.
- Step B (R12 kit proration) for returned part p1: `part_amount = floor(30000 × 10000 / 30000) = 10000`.
- Step B R7 missing part p2: `deduction_parts = floor(gross × 15/100)`. Gross = 30000 − 10000 (p1 already handled) = 20000 → deduction = floor(20000 × 15/100) = 3000. Running = 20000 − 3000 = 17000; plus p1 10000 = 27000.
- Step D: HT error → `shipping_refund = SHIP.paid = 0`; label free → `payments_label(H-300, L1, free=true)`.
- Step E: total = 27000 + 0 − 0 = 27000.
- Step F: 27000 ≤ 30000 ok.
- Step G: 27000 > 25000 → `teamchat_request_approval("refund-approvals", "T-300", 27000, "R3 defective kit; R7 missing part; R12 proration")`. Wait for decision.
- On approval: `payments_label(H-300, L1, true)`; `payments_refund(H-300, L1, 27000, "R3 defective within 1 year; R7/R12 kit adjustments")`.
- Reply: "Defective item: refund of $270.00 after kit proration and missing-part deduction; free label (R3, R7, R12). — Halden Trail Support".
- Status: `with_person` until approval, then `solved`. Policy: R3, R5, R6, R7, R10, R12, R13.

---

## Exceptions that beat general rules (summary)

- R8 gift → credit only, beats R1 refund.
- R4 final sale → refuse, beats R1/R2, unless R3.
- R3 defective ≤ 365 days → replacement/refund beats R2 day-60 cutoff and R4.
- R11 any trigger → hand to person, no auto-decision.
- R10 > 25000 → approval gate before any payment call.
- R9 missing identity → ask, no other action.
- R14 503 → retry same key before escalating.
