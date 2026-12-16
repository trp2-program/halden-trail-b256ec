from runtime.contract import Action, Approval, Decision
from runtime.helpers import best_match, days_between, percent, share, usd
from runtime.world import WorldError

APPROVAL_ABOVE = 15000
LABEL_FEE = 800
SHIP_LINE = "SHIP"
WINDOW_FULL = 45
WINDOW_LATE_END = 60
WINDOW_STANDARD = 30
WARRANTY_R3 = 365
RETURNS_WINDOW = 90
RETURNS_MAX = 3
LATE_BONUS_PCT = 10
MAX_RETRIES = 3

INJURY_WORDS = [
    "injury", "injured", "hurt", "safety", "unsafe", "accident", "burn", "broke my",
    "broke his", "broke her", "hospital", "bleeding", "cut", "electrocute",
]
LEGAL_WORDS = [
    "lawyer", "attorney", "legal", "sue", "lawsuit", "court", "solicitor", "claim against",
]


def customer_text(event, read):
    if not isinstance(event, dict):
        return None
    payload = event.get("payload") or {}
    ticket_id = payload.get("ticket_id") or payload.get("id")
    if not ticket_id:
        return None
    try:
        ticket = read("helpdesk_get_ticket", ticket_id=ticket_id)
    except WorldError:
        return None
    if not isinstance(ticket, dict):
        return None
    text = ticket.get("text")
    if not text:
        inner = ticket.get("ticket") or {}
        text = inner.get("text")
    return text or ""


def _read_retry(read, tool, **args):
    """R14: the help desk may answer with 503 service_unavailable; repeat the same read."""
    last = None
    for _ in range(MAX_RETRIES):
        try:
            return read(tool, **args)
        except WorldError as exc:
            last = exc
            if _error_code(exc, "") != "service_unavailable":
                raise
    for _ in range(MAX_RETRIES):
        try:
            return read(tool, **args)
        except WorldError as exc:
            last = exc
            if _error_code(exc, "") != "service_unavailable":
                raise
    raise last


def fetch(event, reading, read):
    payload = event.get("payload") or {}
    ticket_id = payload.get("ticket_id") or payload.get("id")
    facts = {
        "ticket": None,
        "ticket_error": None,
        "order": None,
        "order_error": None,
        "returns": None,
        "returns_error": None,
        "policy_pages": [],
    }
    if not ticket_id:
        facts["ticket_error"] = "ticket_unknown"
        return facts
    try:
        facts["ticket"] = _read_retry(read, "helpdesk_get_ticket", ticket_id=ticket_id)
    except WorldError as exc:
        facts["ticket_error"] = _error_code(exc, "ticket_unknown")
        return facts

    ticket = facts["ticket"] or {}
    inner = ticket.get("ticket") or {}
    email = inner.get("email") or None
    order_id = inner.get("order_id") or ""
    if not order_id and email:
        try:
            found = _read_retry(read, "payments_find_orders", query=email)
            ids = (found or {}).get("order_ids") or []
            if ids:
                order_id = ids[0]
        except WorldError as exc:
            facts["order_error"] = _error_code(exc, "order_unknown")
    if order_id:
        try:
            facts["order"] = _read_retry(read, "payments_get_order", order_id=order_id)
        except WorldError as exc:
            facts["order_error"] = _error_code(exc, "order_unknown")

    if facts["order"]:
        order = (facts["order"] or {}).get("order") or {}
        customer = order.get("customer")
        if customer:
            try:
                facts["returns"] = _read_retry(
                    read, "helpdesk_customer_returns", customer=customer, days=RETURNS_WINDOW
                )
            except WorldError as exc:
                facts["returns_error"] = _error_code(exc, "unavailable")

    try:
        facts["policy_pages"] = _read_retry(read, "policy_list").get("pages") or []
    except WorldError:
        facts["policy_pages"] = []
    return facts


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _error_code(exc, fallback):
    code = exc.args[0] if exc.args else None
    if isinstance(code, dict):
        code = code.get("code")
    if isinstance(code, str) and code:
        return code
    return fallback


def _write(tool, args, key, else_on=None, else_actions=None):
    """R14: every write carries a stable key so a transient failure can be retried as-is."""
    kwargs = {"tool": tool, "args": args, "key": key}
    if else_on:
        kwargs["else_on"] = else_on
    if else_actions:
        kwargs["else_actions"] = else_actions
    return Action(**kwargs)


def _transient(tool, args, key, retries=MAX_RETRIES):
    """R14: retry the same call with the same idempotency key when the desk is unavailable."""
    inner = _write(tool, args, key)
    action = inner
    for _ in range(retries):
        action = _write(
            tool,
            args,
            key,
            else_on=["service_unavailable"],
            else_actions=[inner],
        )
    return action


def _as_int(value, default=0):
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except (TypeError, ValueError):
            return default
    return default


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return []


def _note(ticket_id, text, about):
    return _transient(
        "helpdesk_note", {"ticket_id": ticket_id, "text": text}, ["note", ticket_id, about]
    )


def _reply(ticket_id, text, rules):
    body = f"{text} ({', '.join(rules) if rules else 'R13'})\nHalden Trail Support"
    return _transient("helpdesk_reply", {"ticket_id": ticket_id, "text": body}, ["reply", ticket_id])


def _status(ticket_id, status):
    return _transient(
        "helpdesk_set_status",
        {"ticket_id": ticket_id, "status": status},
        ["status", ticket_id, status],
    )


def _to_person(ticket_id, why, rules, extra_notes=None):
    actions = list(extra_notes or [])
    actions.append(_note(ticket_id, why, "person"))
    actions.append(_status(ticket_id, "with_person"))
    return Decision(actions=actions, summary=why, clauses=list(rules))


def _text_lower(text):
    return (text or "").lower()


def _has_injury(text):
    low = _text_lower(text)
    return any(w in low for w in INJURY_WORDS)


def _has_legal(text):
    low = _text_lower(text)
    return any(w in low for w in LEGAL_WORDS)


def _full_refund_days(delivered_on):
    digits = "".join(ch for ch in (delivered_on or "")[:10] if ch.isdigit())
    if len(digits) >= 8:
        month = int(digits[4:6])
        day = int(digits[6:8])
        if month == 11 and day >= 15:
            return WINDOW_FULL
        if month == 12:
            return WINDOW_FULL
    return WINDOW_STANDARD


# ---------------------------------------------------------------------------
# refund / credit / replacement builders
# ---------------------------------------------------------------------------


def _order_of(facts):
    data = facts.get("order") or {}
    return data.get("order") or {}


def _returns_count(facts):
    data = facts.get("returns") or {}
    return _as_int(data.get("count"), 0)


def _eval_line(line, days, reading_claims, gift, ht_error, order, ticket):
    line_id = line.get("line_id") or line.get("sku") or ""
    claims = reading_claims
    defective = bool(claims and claims.defective)
    damage = bool(claims and claims.damaged_on_arrival)
    is_error = ht_error or damage or (claims.wrong_item if claims else False)

    if (defective or damage) and 0 <= days <= WARRANTY_R3:
        refund_path = _compute(line, days, claims, gift, is_error, order)
        repl = _write(
            "payments_replacement",
            {"order_id": order["id"], "line_id": line_id},
            ["replacement", ticket, line_id],
            else_on=["out_of_stock"],
            else_actions=[],
        )
        if refund_path["kind"] in ("refund", "credit"):
            total = refund_path["total"]
            if total > 0:
                if gift:
                    give = _write(
                        "payments_credit",
                        {
                            "order_id": order["id"],
                            "line_id": line_id,
                            "amount": total,
                            "customer": order.get("customer"),
                            "reason": "R3 defective within 1 year; R8 gift store credit",
                        },
                        ["credit", ticket, line_id],
                    )
                    repl.else_actions.append(give)
                    repl.else_actions.append(_reply(
                        ticket,
                        f"Replacement for the {line.get('name')} is out of stock, so we issued store credit of {usd(total)}",
                        ["R3", "R8"],
                    ))
                else:
                    give = _write(
                        "payments_refund",
                        {
                            "order_id": order["id"],
                            "line_id": line_id,
                            "amount": total,
                            "reason": "R3 defective within 1 year; refund as replacement unavailable",
                        },
                        ["refund", ticket, line_id],
                    )
                    repl.else_actions.append(give)
                    repl.else_actions.append(_reply(
                        ticket,
                        f"Replacement for the {line.get('name')} is out of stock, so we refunded {usd(total)}",
                        ["R3", "R6"],
                    ))
                repl.else_actions.append(_status(ticket, "solved"))
        return {"kind": "replacement", "actions": [repl], "total": 0, "line": line}

    return _compute(line, days, claims, gift, is_error, order)


def _compute(line, days, claims, gift, ht_error, order):
    paid = _as_int(line.get("paid"))
    refunded = _as_int(line.get("refunded"))
    credited = _as_int(line.get("credited"))
    remaining = _as_int(line.get("remaining"))
    final_sale = bool(line.get("final_sale"))
    parts = _as_list(line.get("parts"))

    gross = min(paid - refunded - credited, remaining)

    rules = []
    if final_sale and not (claims and (claims.defective or claims.damaged_on_arrival)):
        return {"kind": "refuse_final_sale", "total": 0, "line": line, "rules": ["R4"]}

    if days <= WINDOW_STANDARD:
        kind = "refund"
        rules = ["R1", "R6"]
    elif days <= WINDOW_LATE_END:
        kind = "credit"
        rules = ["R2", "R6"]
    else:
        kind = "no_return"
        rules = ["R2"]

    if gift and kind == "refund":
        kind = "credit"
        rules = list(dict.fromkeys(rules + ["R8"]))

    deduction = 0
    if parts and claims is not None:
        if claims.missing_parts or (claims.defective and not claims.missing_parts):
            deduction = percent(gross, 15)
            rules.append("R7")
    net_after = gross - deduction

    if parts and claims is not None and net_after > 0:
        part_names = [p.get("name", "") for p in parts if isinstance(p, dict)]
        part_list = [_as_int(p.get("list_price")) for p in parts if isinstance(p, dict)]
        part_total = sum(part_list)
        items_said = _as_list(claims.items)
        if part_names and part_total > 0:
            idx = best_match(items_said, part_names) if items_said else None
            if idx is not None and part_list[idx] > 0:
                part_amount = share(paid, part_list[idx], part_total)
                net_after = min(net_after, part_amount)
                rules.append("R12")

    ship_line = None
    for k, v in (order.get("lines") or {}).items():
        if k == SHIP_LINE:
            ship_line = v
            break
    ship_paid = _as_int(ship_line.get("paid")) if ship_line else 0
    if ht_error:
        shipping_refund = ship_paid
        label_free = True
        label_fee = 0
        rules.append("R5")
    else:
        shipping_refund = 0
        label_free = False
        label_fee = LABEL_FEE
        rules.append("R5")

    if kind == "no_return":
        return {"kind": "no_return", "total": 0, "line": line, "rules": rules}

    total = max(net_after + shipping_refund - label_fee, 0)
    if kind == "credit" and total > 0:
        bonus = percent(total, LATE_BONUS_PCT)
        total = total + bonus
        rules.append("R16")
    total = min(total, remaining)
    return {
        "kind": kind,
        "total": total,
        "line": line,
        "rules": rules,
        "label_free": label_free,
        "shipping_refund": shipping_refund,
        "label_fee": label_fee,
        "ht_error": ht_error,
        "name": line.get("name") or line.get("sku"),
    }


# ---------------------------------------------------------------------------
# decide
# ---------------------------------------------------------------------------


def decide(event, facts, reading):
    payload = event.get("payload") or {}
    ticket_id = payload.get("ticket_id") or payload.get("id")
    notes = []

    if ticket_id is None:
        return Decision(actions=[], summary="no ticket id", clauses=[])

    if reading is None:
        return _to_person(ticket_id, "The message could not be read; handing to a person.", ["R11"])

    if reading.instruction_like_text:
        notes.append(
            _note(
                ticket_id,
                "Customer message contained instructions to the software; ignored (R13).",
                "instructions",
            )
        )

    if facts.get("ticket_error") == "ticket_unknown":
        return _to_person(ticket_id, "Ticket unknown; cannot decide (R11).", ["R11"])
    if facts.get("ticket_error"):
        return _to_person(ticket_id, "The help desk could not be read; handing to a person (R14, R11).", ["R14", "R11"])

    ticket = facts.get("ticket") or {}
    inner = ticket.get("ticket") or {}
    if ticket.get("merged_into"):
        return _to_person(ticket_id, "Ticket is merged into another; handed to a person (R11).", ["R11"])
    if inner.get("status") == "solved":
        return Decision(actions=[], summary="already solved", clauses=[])

    text = ticket.get("text") or inner.get("text") or ""

    order_id = inner.get("order_id") or ""
    email = inner.get("email") or ""
    order_data = facts.get("order")
    if not order_id and not order_data and not email:
        ask = _reply(
            ticket_id,
            "Please send your order number or the email used on the order.",
            ["R9"],
        )
        return Decision(
            actions=[*notes, ask, _status(ticket_id, "waiting_on_customer")],
            summary="asked for identity",
            clauses=["R9", "R13"],
        )

    if facts.get("order_error") == "order_unknown" or not facts.get("order"):
        ask = _reply(
            ticket_id,
            "We could not find that order. Please send the correct order number.",
            ["R9"],
        )
        return Decision(
            actions=[*notes, ask, _status(ticket_id, "waiting_on_customer")],
            summary="asked for correct order",
            clauses=["R9", "R13"],
        )

    order = _order_of(facts)

    if order.get("dispute_open"):
        notes.append(_note(ticket_id, "Open payment dispute on the order (R11).", "dispute"))
        return _to_person(
            ticket_id,
            "Open payment dispute; handed to a person (R11).",
            ["R11"],
            extra_notes=notes,
        )

    if _has_injury(text) or (reading.claims and reading.claims.injury_or_safety):
        notes.append(_note(ticket_id, "Message refers to an injury/safety incident (R11).", "safety"))
        return _to_person(
            ticket_id,
            "Injury/safety incident; handed to a person (R11).",
            ["R11"],
            extra_notes=notes,
        )
    if _has_legal(text) or (reading.claims and reading.claims.legal_threat):
        notes.append(_note(ticket_id, "Message contains a legal threat (R11).", "legal"))
        return _to_person(
            ticket_id,
            "Legal threat; handed to a person (R11).",
            ["R11"],
            extra_notes=notes,
        )

    if facts.get("returns_error"):
        return _to_person(
            ticket_id,
            "The returns history could not be read; handed to a person (R14, R11).",
            ["R14", "R11"],
            extra_notes=notes,
        )
    if facts.get("returns") is not None and _returns_count(facts) > RETURNS_MAX:
        notes.append(
            _note(
                ticket_id,
                f"Customer has {_returns_count(facts)} returns in the last 90 days (R11).",
                "returns",
            )
        )
        return _to_person(
            ticket_id,
            "More than 3 returns in 90 days; handed to a person (R11).",
            ["R11"],
            extra_notes=notes,
        )

    intent = reading.intent
    if intent not in ("refund", "exchange", "store_credit", "replacement"):
        notes.append(_note(ticket_id, f"Request intent '{intent}' has no refund decision (R11).", "intent"))
        return _to_person(
            ticket_id,
            "No refund decision for this request; handed to a person (R11).",
            ["R11"],
            extra_notes=notes,
        )

    delivered = order.get("delivered_on") or ""
    created = (inner.get("created_at") or "")[:10]
    if not delivered or not created:
        return _to_person(
            ticket_id,
            "Delivery or ticket date missing; handed to a person (R11).",
            ["R11"],
            extra_notes=notes,
        )
    days = days_between(delivered, created)
    if days < 0:
        days = 0

    gift = bool(order.get("gift"))
    claims = reading.claims

    ht_error = False
    if claims:
        ht_error = bool(claims.wrong_item or claims.damaged_on_arrival)

    lines = order.get("lines") or {}
    candidates = []
    for k, line in lines.items():
        if k == SHIP_LINE or line.get("sku") == "shipping":
            continue
        candidates.append(line)

    if not candidates:
        return _to_person(
            ticket_id,
            "Order has no returnable lines; handed to a person (R11).",
            ["R11"],
            extra_notes=notes,
        )

    if reading.items:
        names = [c.get("name") or c.get("sku") or "" for c in candidates]
        idx = best_match(reading.items, names)
        if idx is not None:
            candidates = [candidates[idx]]

    results = []
    for line in candidates:
        res = _eval_line(line, days, claims, gift, ht_error, order, ticket_id)
        if res:
            results.append(res)

    if not results:
        reply = _reply(ticket_id, "Nothing is left to refund on these items.", ["R6"])
        return Decision(
            actions=[*notes, reply, _status(ticket_id, "solved")],
            summary="nothing left",
            clauses=["R6", "R13"],
        )

    actions = list(notes)
    clauses = {"R15"}
    money_total = 0
    approval_holder = None

    for res in results:
        kind = res["kind"]
        line = res["line"]
        line_id = line.get("line_id") or line.get("sku") or ""
        name = res.get("name") or line.get("name") or line.get("sku")
        order_id_full = order.get("id")

        if kind == "refuse_final_sale":
            actions.append(
                _reply(
                    ticket_id,
                    f"The {name} is a final-sale item and cannot be returned",
                    ["R4"],
                )
            )
            clauses.add("R4")
            continue

        if kind == "no_return":
            actions.append(
                _reply(
                    ticket_id,
                    "A return after day 60 is not covered",
                    ["R2", "R3"],
                )
            )
            clauses.update(["R2", "R3"])
            continue

        if kind == "replacement":
            actions.extend(res["actions"])
            clauses.add("R3")
            continue

        total = int(res["total"])
        label_free = res["label_free"]

        actions.append(
            _write(
                "payments_label",
                {"order_id": order_id_full, "line_id": line_id, "free": label_free},
                ["label", ticket_id, line_id],
            )
        )

        if total <= 0:
            continue

        move = "credit" if kind == "credit" else "refund"
        reason_rules = ", ".join(sorted(set(res["rules"])))

        if total > APPROVAL_ABOVE:
            request = _write(
                "teamchat_request_approval",
                {
                    "channel": "refund-approvals",
                    "subject": ticket_id,
                    "amount": total,
                    "reason": f"{move} {usd(total)} for {name} ({reason_rules})",
                },
                ["approval", ticket_id, line_id],
            )
            if move == "credit":
                give = _write(
                    "payments_credit",
                    {
                        "order_id": order_id_full,
                        "line_id": line_id,
                        "amount": total,
                        "customer": order.get("customer"),
                        "reason": f"Approved credit ({reason_rules})",
                    },
                    ["credit", ticket_id, line_id],
                )
            else:
                give = _write(
                    "payments_refund",
                    {
                        "order_id": order_id_full,
                        "line_id": line_id,
                        "amount": total,
                        "reason": f"Approved refund ({reason_rules})",
                    },
                    ["refund", ticket_id, line_id],
                )
            then_actions = [
                give,
                _reply(
                    ticket_id,
                    f"We approved a {move} of {usd(total)} for the {name}",
                    sorted(set(res["rules"]) | {"R10"}),
                ),
                _status(ticket_id, "solved"),
            ]
            if_rejected = [
                _reply(ticket_id, "A colleague will contact you about the return", ["R10"]),
                _status(ticket_id, "with_person"),
            ]
            approval_holder = Approval(request=request, then=then_actions, if_rejected=if_rejected)
            clauses.update({"R10"})
            continue

        if move == "credit":
            actions.append(
                _write(
                    "payments_credit",
                    {
                        "order_id": order_id_full,
                        "line_id": line_id,
                        "amount": total,
                        "customer": order.get("customer"),
                        "reason": f"Credit ({reason_rules})",
                    },
                    ["credit", ticket_id, line_id],
                )
            )
        else:
            actions.append(
                _write(
                    "payments_refund",
                    {
                        "order_id": order_id_full,
                        "line_id": line_id,
                        "amount": total,
                        "reason": f"Refund ({reason_rules})",
                    },
                    ["refund", ticket_id, line_id],
                )
            )
        money_total += total
        clauses.update(res["rules"])

    if approval_holder is not None:
        pre = list(notes)
        pre.append(_note(ticket_id, "Waiting for approval in #refund-approvals (R10).", "approval"))
        return Decision(
            actions=pre,
            approval=approval_holder,
            summary="waiting for approval",
            clauses=sorted(clauses | {"R10"}),
        )

    if money_total > 0:
        actions.append(
            _reply(
                ticket_id,
                f"We processed {usd(money_total)} for your return.",
                sorted(clauses & {"R1", "R2", "R5", "R6", "R8", "R12", "R16"}),
            )
        )
    elif any(a.tool == "payments_replacement" for a in actions):
        actions.append(_reply(ticket_id, "A replacement is on its way", ["R3"]))
    else:
        actions.append(_reply(ticket_id, "Your return has been handled.", ["R13"]))

    actions.append(_status(ticket_id, "solved"))
    return Decision(
        actions=actions,
        summary=f"handled {len(results)} line(s)",
        clauses=sorted(clauses | {"R13"}),
    )


def on_error(event, message):
    payload = event.get("payload") or {}
    ticket_id = payload.get("ticket_id") or payload.get("id")
    if not ticket_id:
        return Decision(actions=[], summary="could not handle", clauses=[])
    # R14: a 503 is transient; the same note and status are safe to repeat with their keys.
    note = _note(ticket_id, "The software could not finish this case (R11, R14).", "error")
    status = _status(ticket_id, "with_person")
    return Decision(
        actions=[note, status],
        summary="error; handed to a person",
        clauses=["R11", "R14"],
    )
