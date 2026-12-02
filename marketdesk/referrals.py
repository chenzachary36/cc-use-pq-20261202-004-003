"""跨片区转介的三方确认、受限查阅和历史结论引用。"""

from . import audit, identity, materials
from .contracts import (
    fields, forbidden, identifier, integer, missing, stale,
)

REFERRAL_LIFETIME = 7 * 86_400
ACTIVE_STATES = ("requested", "out_confirmed")
TERMINAL_STATES = ("completed", "withdrawn", "expired")


def load(db, code):
    row = db.execute("SELECT * FROM referrals WHERE code=?", (identifier(code, "转介编号"),)).fetchone()
    if row is None:
        missing()
    return row


def effective_state(row, now):
    if row["state"] in ACTIVE_STATES and now >= row["expires"]:
        return "expired"
    return row["state"]


def active_for(db, case_id):
    return db.execute(
        "SELECT * FROM referrals WHERE case_id=? AND state IN ('requested','out_confirmed') ORDER BY code",
        (case_id,),
    ).fetchall()


def pending_items(db, row):
    """目标站接收前可看的当前待核验项，只含类别和状态，不含摘要。"""
    items = []
    for entry in materials.progress(db, row):
        if entry["status"] != "verified":
            items.append({"category": entry["category"], "status": entry["status"]})
    return items


def same_intent(row, data):
    """三方意见须指同一申请、目标站和当时办理轮次。"""
    return (identifier(data["case"], "申请编号") == row["case_id"]
            and identifier(data["target_office"], "目标站") == row["target_office"]
            and integer(data["cycle"], "办理轮次", low=1) == row["cycle"])


def request(db, who, now, data):
    fields(data, ("case", "target_office", "referral", "expires"))
    case_row = materials.case(db, data["case"])
    materials.owner(who, case_row)
    identity.require_fresh(db, who, now)
    materials.accepting(case_row)
    target = identity.office(db, identifier(data["target_office"], "目标站"))
    source = identity.office(db, case_row["office"])
    if target["code"] == source["code"] or target["area"] == source["area"]:
        stale("same_area_referral", "目标站须属于其他服务片区")
    end = integer(data["expires"], "请求有效期", low=now + 1, high=now + REFERRAL_LIFETIME)
    code = identifier(data["referral"], "转介编号")
    active = active_for(db, case_row["code"])
    if active:
        stale("referral_open", "该申请已有进行中的转介请求")
    if db.execute("SELECT 1 FROM referrals WHERE code=?", (code,)).fetchone():
        stale("referral_exists", "转介编号已使用")
    db.execute(
        """INSERT INTO referrals(code,case_id,owner,source_office,target_office,cycle,case_version,
               requested,expires,state)
           VALUES(?,?,?,?,?,?,?,?,?,'requested')""",
        (code, case_row["code"], who.code, source["code"], target["code"], case_row["cycle"],
         case_row["version"], now, end),
    )
    audit.log(db, now, who.code, "referral_requested", code, cid=case_row["code"],
              offices=(source["code"],), detail={"target": target["code"], "expires": end,
                                                  "cycle": case_row["cycle"]})
    return view(db, who, now, {"referral": code})


def confirm_out(db, who, now, data):
    fields(data, ("referral", "case", "target_office", "cycle"))
    row = load(db, data["referral"])
    case_row = materials.case(db, row["case_id"])
    if who.role != "coordinator" or who.office != row["source_office"]:
        forbidden()
    identity.require_fresh(db, who, now)
    if effective_state(row, now) != "requested":
        stale("referral_not_pending", "转介请求已不待原站确认")
    if not same_intent(row, data):
        stale("referral_intent_changed", "三方意见须指向同一申请、目标站和办理轮次")
    db.execute(
        "UPDATE referrals SET state='out_confirmed',out_confirmed=? WHERE code=? AND state='requested'",
        (now, row["code"]),
    )
    audit.log(db, now, who.code, "referral_out_confirmed", row["code"], cid=case_row["code"],
              offices=(row["source_office"],), detail={"target": row["target_office"], "cycle": row["cycle"]})
    return view(db, who, now, {"referral": row["code"]})


def confirm_in(db, who, now, data):
    fields(data, ("referral", "case", "target_office", "cycle"))
    row = load(db, data["referral"])
    case_row = materials.case(db, row["case_id"])
    if who.role != "coordinator" or who.office != row["target_office"]:
        forbidden()
    identity.require_fresh(db, who, now)
    if effective_state(row, now) == "expired":
        stale("referral_expired", "转介请求已过有效期")
    if row["state"] != "out_confirmed":
        stale("referral_not_ready", "原站尚未确认可转出")
    if not same_intent(row, data):
        stale("referral_intent_changed", "三方意见须指向同一申请、目标站和办理轮次")
    target = identity.office(db, row["target_office"])
    materials.accepting(case_row)
    ended = materials.withdraw_matching(db, now, "case_id=?", (case_row["code"],), "referral_transferred")
    changed = materials.next_version(db, now, case_row["code"])
    db.execute(
        """UPDATE cases SET office=?,version=version+1,changed=? WHERE code=?""",
        (target["code"], now, case_row["code"]),
    )
    db.execute(
        """UPDATE referrals SET state='completed',completed=?,ended=?,close_reason='accepted'
           WHERE code=? AND state='out_confirmed'""",
        (now, now, row["code"]),
    )
    audit.log(db, now, who.code, "referral_completed", row["code"], cid=case_row["code"],
              offices=(row["source_office"], target["code"]),
              detail={"from": row["source_office"], "to": target["code"], "cycle": row["cycle"],
                      "ended_permissions": ended})
    refreshed = load(db, row["code"])
    return projection(db, who, refreshed, now) | {
        "case": case_row["code"], "version": changed["version"] + 1, "office": target["code"],
        "ended_permissions": ended,
    }


def withdraw(db, who, now, data):
    fields(data, ("referral",))
    row = load(db, data["referral"])
    if who.role != "resident" or who.code != row["owner"]:
        forbidden()
    identity.require_fresh(db, who, now)
    if effective_state(row, now) not in ACTIVE_STATES:
        stale("referral_final", "转介已结束，无法撤回")
    db.execute(
        """UPDATE referrals SET state='withdrawn',ended=?,close_reason='resident_withdrew'
           WHERE code=? AND state IN ('requested','out_confirmed')""",
        (now, row["code"]),
    )
    audit.log(db, now, who.code, "referral_withdrawn", row["code"], cid=row["case_id"],
              offices=(row["source_office"],), detail={"target": row["target_office"]})
    return projection(db, who, load(db, row["code"]), now)


def expire_overdue(db, now):
    rows = db.execute(
        "SELECT * FROM referrals WHERE state IN ('requested','out_confirmed') AND expires<=? ORDER BY code",
        (now,),
    ).fetchall()
    for row in rows:
        db.execute(
            "UPDATE referrals SET state='expired',ended=?,close_reason='expired' WHERE code=?",
            (now, row["code"]),
        )
        audit.log(db, now, "system", "referral_expired", row["code"], cid=row["case_id"],
                  offices=(row["source_office"],), detail={"target": row["target_office"]})
    return [row["code"] for row in rows]


def projection(db, who, row, now):
    state = effective_state(row, now)
    result = {
        "referral": row["code"], "case": row["case_id"], "target_office": row["target_office"],
        "source_office": row["source_office"], "cycle": row["cycle"], "state": state,
        "requested": row["requested"], "expires": row["expires"],
        "out_confirmed": row["out_confirmed"], "completed": row["completed"],
        "close_reason": row["close_reason"],
    }
    case_row = materials.case(db, row["case_id"])
    pre_accept = who.role == "coordinator" and who.office == row["target_office"] and state != "completed"
    if pre_accept:
        # 接收前只暴露业务类别、待核验项和有效期，材料摘要仍归原授权范围。
        result["topic"] = case_row["topic"]
        result["pending_items"] = pending_items(db, case_row)
    else:
        result["topic"] = case_row["topic"]
        result["case_version"] = case_row["version"]
        if who.code == row["owner"] or who.office in {row["source_office"], row["target_office"]}:
            result["pending_items"] = pending_items(db, case_row)
    return result


def view(db, who, now, data):
    fields(data, ("referral",))
    row = load(db, data["referral"])
    case_row = materials.case(db, row["case_id"])
    allowed = (
        who.role == "resident" and who.code == row["owner"]
        or who.role in {"coordinator", "auditor"} and who.office in {row["source_office"], row["target_office"]}
    )
    if not allowed:
        missing()
    return projection(db, who, row, now)


def index(db, who, now, data):
    fields(data, optional=("after", "limit", "state", "case"))
    from .contracts import choose
    after = identifier(data["after"], "游标") if "after" in data else ""
    size = integer(data.get("limit", 30), "页长", low=1, high=100)
    wanted = choose(data["state"], ACTIVE_STATES + TERMINAL_STATES, "转介状态") if "state" in data else None
    if who.role == "resident":
        clause, args = "owner=?", [who.code]
    elif who.role in {"coordinator", "auditor"}:
        clause, args = "(source_office=? OR target_office=?)", [who.office, who.office]
    else:
        forbidden()
    if "case" in data:
        clause += " AND case_id=?"
        args.append(identifier(data["case"], "申请编号"))
    if wanted in ACTIVE_STATES:
        if wanted == "expired":
            clause += " AND state IN ('requested','out_confirmed') AND expires<=?"
            args.append(now)
        else:
            clause += " AND state=? AND expires>?"
            args.extend((wanted, now))
    elif wanted is not None:
        clause += " AND state=?"
        args.append(wanted)
    rows = db.execute(
        f"SELECT * FROM referrals WHERE {clause} AND code>? ORDER BY code LIMIT ?",
        (*args, after, size + 1),
    ).fetchall()
    items = [projection(db, who, row, now) for row in rows[:size]]
    return {"items": items, "next_after": rows[size - 1]["code"] if len(rows) > size else None}


def adoption_row(db, case_id, seq):
    return db.execute(
        "SELECT * FROM finding_adoptions WHERE case_id=? AND finding_seq=?", (case_id, seq),
    ).fetchone()


def adoptions_for(db, case_id):
    return db.execute(
        "SELECT * FROM finding_adoptions WHERE case_id=? ORDER BY finding_seq", (case_id,),
    ).fetchall()


def cite_finding(db, who, now, data):
    fields(data, ("case", "finding", "referral"))
    case_row = materials.case(db, data["case"])
    materials.owner(who, case_row)
    identity.require_fresh(db, who, now)
    seq = integer(data["finding"], "结论序号", low=1, high=2**63 - 1)
    finding = db.execute("SELECT * FROM findings WHERE seq=?", (seq,)).fetchone()
    if finding is None or finding["case_id"] != case_row["code"]:
        missing()
    referral = load(db, data["referral"])
    source_area = identity.office(db, referral["source_office"])["area"]
    finding_area = identity.office(db, finding["office"], live=False)["area"]
    if (referral["state"] != "completed" or referral["case_id"] != case_row["code"]
            or referral["target_office"] != case_row["office"]
            or finding_area != source_area):
        stale("referral_not_adoptable", "该结论不属于本次已生效的跨片区转介")
    if adoption_row(db, case_row["code"], seq) is not None:
        stale("finding_already_cited", "该历史结论已申请引用")
    db.execute(
        """INSERT INTO finding_adoptions(case_id,finding_seq,category,referral,source_office,resident_consented)
           VALUES(?,?,?,?,?,?)""",
        (case_row["code"], seq, finding["category"], referral["code"], finding["office"], now),
    )
    audit.log(db, now, who.code, "finding_cited", str(seq), cid=case_row["code"],
              offices=(case_row["office"],), detail={"category": finding["category"], "referral": referral["code"]})
    return {"case": case_row["code"], "finding": seq, "category": finding["category"],
            "referral": referral["code"], "resident_consented": now, "recognized": None}


def recognize_finding(db, who, now, data):
    fields(data, ("case", "finding"))
    case_row = materials.case(db, data["case"])
    if who.role != "coordinator" or who.office != case_row["office"]:
        forbidden()
    identity.require_fresh(db, who, now)
    seq = integer(data["finding"], "结论序号", low=1, high=2**63 - 1)
    adoption = adoption_row(db, case_row["code"], seq)
    if adoption is None:
        missing()
    if adoption["recognized"] is not None:
        stale("finding_already_recognized", "该结论当地已确认接受")
    db.execute(
        "UPDATE finding_adoptions SET recognized=? WHERE case_id=? AND finding_seq=?",
        (now, case_row["code"], seq),
    )
    audit.log(db, now, who.code, "finding_recognized", str(seq), cid=case_row["code"],
              offices=(case_row["office"],), detail={"category": adoption["category"]})
    return {"case": case_row["code"], "finding": seq, "category": adoption["category"],
            "resident_consented": adoption["resident_consented"], "recognized": now}
