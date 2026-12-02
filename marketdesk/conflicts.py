"""按办件范围登记回避线索、双人核对并保护待复核的核验与签章。"""

import secrets

from . import audit, identity, materials
from .contracts import (
    CONFLICT_REASONS, CONFLICT_STATES, ROLE_CATEGORY, choose, fields, forbidden,
    identifier, integer, missing, refuse, stale,
)

REGULATED_REASON = "conflict_declared"


def new_code():
    return "cf-" + secrets.token_hex(12)


def read(db, code):
    row = db.execute("SELECT * FROM conflicts WHERE code=?", (identifier(code, "回避线索编号"),)).fetchone()
    if row is None:
        missing()
    return row


def active_for(db, case_id, kind, reviewer):
    return db.execute(
        """SELECT * FROM conflicts WHERE case_id=? AND category=? AND reviewer=?
           AND state IN ('open','confirmed','disputed') ORDER BY code LIMIT 1""",
        (case_id, kind, reviewer),
    ).fetchone()


def require_clear(db, case_id, kind, reviewer):
    """派工与提交结论都不能绕过未核清的回避线索。"""
    if active_for(db, case_id, kind, reviewer):
        stale("conflict_review_required", "该核验人对此项材料存在待核清的回避线索")


def pending_findings(db, case_id):
    return db.execute(
        """SELECT DISTINCT f.seq FROM findings f JOIN finding_reviews r ON r.finding=f.seq
           WHERE f.case_id=? AND r.state='pending' ORDER BY f.seq""",
        (case_id,),
    ).fetchall()


def mark_findings(db, now, row):
    """暂停相应材料已提交结论的使用，旧结论本身仍完整保留。"""
    items = db.execute(
        "SELECT seq FROM findings WHERE case_id=? AND category=? AND reviewer=? ORDER BY seq",
        (row["case_id"], row["category"], row["reviewer"]),
    ).fetchall()
    for item in items:
        db.execute(
            """INSERT INTO finding_reviews(finding,conflict,state,updated) VALUES(?,?,'pending',?)
               ON CONFLICT(finding,conflict) DO UPDATE SET state='pending',updated=excluded.updated""",
            (item["seq"], row["code"], now),
        )
    return [item["seq"] for item in items]


def mark_certificates(db, now, row):
    """签章先完成时，已出具文件不重写，只让办件方核对当时内容。"""
    if row["signing_order"] != "signed_before_review":
        return []
    docs = db.execute("SELECT code FROM certificates WHERE case_id=? ORDER BY seq", (row["case_id"],)).fetchall()
    for doc in docs:
        db.execute(
            """INSERT INTO certificate_reviews(certificate,conflict,state,created)
               VALUES(?,?,'needs_check',?) ON CONFLICT(certificate,conflict) DO NOTHING""",
            (doc["code"], row["code"], now),
        )
    return [doc["code"] for doc in docs]


def participant(db, who, row):
    return who.code in {row["reporter"], row["reviewer"]} or who.code == materials.case(db, row["case_id"])["owner"]


def view(db, who, row):
    result = {
        "conflict": row["code"], "case": row["case_id"], "category": row["category"],
        "state": row["state"], "signing_order": row["signing_order"],
        "created": row["created"], "resolved": row["resolved"], "decision": row["decision"],
        "replacement": row["replacement"],
    }
    if participant(db, who, row):
        result["reviewer"] = row["reviewer"]
        result["reporter"] = row["reporter"]
    if who.role in {"coordinator", "auditor"} or participant(db, who, row):
        result["reason"] = row["reason"]
    else:
        result.pop("reason")
    votes = db.execute(
        "SELECT role FROM conflict_votes WHERE conflict=? ORDER BY role", (row["code"],)
    ).fetchall()
    held = {item["role"] for item in votes}
    result["votes_received"] = sorted(held)
    if row["state"] == "disputed":
        result["awaiting"] = ["coordinator", "auditor"]
    elif row["state"] in {"confirmed", "declined"}:
        result["awaiting"] = []
    else:
        result["awaiting"] = sorted({"coordinator", "auditor"} - held)
    return result


def details(db, who, now, data):
    """参与者只看到受控状态，双人核对角色另看到双方意见。"""
    fields(data, ("conflict",))
    row = read(db, data["conflict"])
    case_row = materials.case(db, row["case_id"])
    reviewer_office = identity.lookup(db, row["reviewer"])["office"]
    coordinator = who.role == "coordinator" and who.office == case_row["office"]
    auditor = who.role == "auditor" and who.office == reviewer_office
    if not (coordinator or auditor or participant(db, who, row)):
        missing()
    if not (coordinator or auditor):
        return view(db, who, row)
    votes = db.execute(
        "SELECT role,decision,decided FROM conflict_votes WHERE conflict=? ORDER BY role", (row["code"],)
    ).fetchall()
    return view(db, who, row) | {"decisions": [dict(vote) for vote in votes]}


def open_certificate_checks(db, case_id):
    return db.execute(
        """SELECT count(*) AS outstanding FROM certificate_reviews r
           JOIN certificates c ON c.code=r.certificate
           WHERE c.case_id=? AND r.state='needs_check'""",
        (case_id,),
    ).fetchone()["outstanding"]


def register(db, who, now, data):
    fields(data, ("case", "category", "reason"), ("permission",))
    case_row = materials.case(db, data["case"])
    kind = choose(data["category"], set(ROLE_CATEGORY.values()), "材料类别")
    reason = choose(data["reason"], CONFLICT_REASONS, "回避原因")
    if kind not in materials.expected_categories(case_row):
        stale("category_not_requested", "当前业务清单不要求这类材料")
    if who.role == "resident":
        materials.owner(who, case_row)
    elif who.role in ROLE_CATEGORY:
        if ROLE_CATEGORY[who.role] != kind:
            forbidden()
    else:
        forbidden()
    grants = db.execute(
        "SELECT reviewer FROM permissions WHERE case_id=? AND category=?",
        (case_row["code"], kind),
    ).fetchall()
    reviewed = db.execute(
        "SELECT DISTINCT reviewer FROM findings WHERE case_id=? AND category=?",
        (case_row["code"], kind),
    ).fetchall()
    reviewers = {item["reviewer"] for item in grants} | {item["reviewer"] for item in reviewed}
    if not reviewers:
        stale("reviewer_unknown", "该项材料还没有可识别的原核验人")
    chosen = identifier(data["permission"], "授权编号") if "permission" in data else None
    if chosen:
        named = db.execute("SELECT * FROM permissions WHERE code=?", (chosen,)).fetchone()
        if named is None or named["case_id"] != case_row["code"] or named["category"] != kind:
            missing()
        reviewers &= {named["reviewer"]}
        if not reviewers:
            stale("reviewer_unknown", "该授权与所指材料或申请不符")
    if who.role in ROLE_CATEGORY:
        reviewer = who.code
        if reviewer not in reviewers:
            forbidden()
    else:
        if len(reviewers) > 1:
            stale("reviewer_ambiguous", "该项材料存在多名核验人，请指明具体授权")
        reviewer = next(iter(reviewers))
    identity.require_fresh(db, who, now)
    if active_for(db, case_row["code"], kind, reviewer):
        stale("conflict_open", "该核验人在此项材料上已有待核清的回避线索")
    signed = db.execute("SELECT 1 FROM certificates WHERE case_id=? LIMIT 1", (case_row["code"],)).fetchone()
    order = "signed_before_review" if signed else "review_before_signing"
    code = new_code()
    db.execute(
        """INSERT INTO conflicts(code,case_id,category,reviewer,reporter,reason,state,signing_order,created)
           VALUES(?,?,?,?,?,?,'open',?,?)""",
        (code, case_row["code"], kind, reviewer, who.code, reason, order, now),
    )
    ended = materials.withdraw_matching(
        db, now, "case_id=? AND category=? AND reviewer=?",
        (case_row["code"], kind, reviewer), REGULATED_REASON,
    )
    row = read(db, code)
    paused = mark_findings(db, now, row)
    marked = mark_certificates(db, now, row)
    reviewer_office = identity.lookup(db, reviewer)["office"]
    audit.log(db, now, who.code, "conflict_declared", code, cid=case_row["code"],
              offices=(case_row["office"], reviewer_office), detail={"category": kind})
    return view(db, who, row) | {
        "ended_permissions": ended, "paused_findings": paused, "certificates_marked": marked,
    }


def decide(db, who, now, data):
    fields(data, ("conflict", "decision", "reason"))
    row = read(db, data["conflict"])
    case_row = materials.case(db, row["case_id"])
    if who.role == "coordinator":
        if who.office != case_row["office"]:
            forbidden()
        role = "coordinator"
    elif who.role == "auditor":
        reviewer_office = identity.lookup(db, row["reviewer"])["office"]
        if who.office != reviewer_office:
            forbidden()
        if who.code in {row["reporter"], row["reviewer"], case_row["owner"]}:
            forbidden()
        role = "auditor"
    else:
        forbidden()
    if row["state"] not in {"open", "disputed"}:
        stale("conflict_resolved", "该回避线索已经核清")
    identity.require_fresh(db, who, now)
    decision = choose(data["decision"], {"confirmed", "declined"}, "核对意见")
    reason = choose(data["reason"], CONFLICT_REASONS, "回避原因")
    if decision == "confirmed" and reason != row["reason"]:
        refuse("conflict_reason", "确认回避时须沿用登记的原因类别")
    if db.execute("SELECT 1 FROM conflict_votes WHERE conflict=? AND role=?", (row["code"], role)).fetchone():
        if row["state"] != "disputed":
            stale("conflict_vote_exists", "本岗位已经提出核对意见")
        db.execute(
            "UPDATE conflict_votes SET actor=?,decision=?,decided=? WHERE conflict=? AND role=?",
            (who.code, decision, now, row["code"], role),
        )
    else:
        db.execute(
            "INSERT INTO conflict_votes(conflict,role,actor,decision,decided) VALUES(?,?,?,?,?)",
            (row["code"], role, who.code, decision, now),
        )
    votes = db.execute("SELECT decision FROM conflict_votes WHERE conflict=?", (row["code"],)).fetchall()
    if len(votes) < 2:
        audit.log(db, now, who.code, "conflict_reviewed", row["code"], cid=case_row["code"],
                  offices=(case_row["office"],), detail={"category": row["category"], "decision": decision})
        return view(db, who, read(db, row["code"])) | {"resolved": None}
    if len({vote["decision"] for vote in votes}) > 1:
        db.execute("UPDATE conflicts SET state='disputed' WHERE code=?", (row["code"],))
        audit.log(db, now, who.code, "conflict_disagreed", row["code"], cid=case_row["code"],
                  offices=(case_row["office"],), detail={"category": row["category"]})
        return view(db, who, read(db, row["code"])) | {"resolved": None}
    final = votes[0]["decision"]
    db.execute("UPDATE conflicts SET state=?,decision=?,resolved=? WHERE code=?",
               (final, final, now, row["code"]))
    result = view(db, who, read(db, row["code"]))
    if final == "declined":
        linked = db.execute(
            "SELECT finding FROM finding_reviews WHERE conflict=? AND state='pending' ORDER BY finding",
            (row["code"],),
        ).fetchall()
        db.execute("UPDATE finding_reviews SET state='cleared',updated=? WHERE conflict=? AND state='pending'",
                   (now, row["code"]))
        still = {item["finding"] for item in pending_findings(db, case_row["code"])}
        result["resumed_findings"] = [item["finding"] for item in linked if item["finding"] not in still]
        result["replacement_required"] = False
        db.execute(
            """UPDATE certificate_reviews SET state='checked',checked=?,checker=?
               WHERE conflict=? AND state='needs_check'""",
            (now, who.code, row["code"]),
        )
    else:
        result["resumed_findings"] = []
        result["replacement_required"] = True
        if row["signing_order"] == "signed_before_review":
            db.execute(
                """UPDATE certificate_reviews SET state='needs_check',checked=NULL,checker=NULL
                   WHERE conflict=? AND state='checked'""",
                (row["code"],),
            )
    audit.log(db, now, who.code, "conflict_resolved", row["code"], cid=case_row["code"],
              offices=(case_row["office"],), detail={"category": row["category"], "decision": final})
    return result


def reprovision(db, who, now, data):
    fields(data, ("conflict", "version", "reviewer", "permission", "expires"))
    from .review import MAX_HOURS, reviewer_role
    row = read(db, data["conflict"])
    case_row = materials.case(db, row["case_id"])
    materials.owner(who, case_row)
    if row["state"] != "confirmed":
        stale("conflict_unconfirmed", "只有确认需回避的线索才重新指定核验人")
    if row["replacement"]:
        prior = db.execute("SELECT state FROM permissions WHERE code=?", (row["replacement"],)).fetchone()
        if prior and prior["state"] != "withdrawn":
            stale("replacement_exists", "该线索已经重新指定过核验人")
    identity.require_fresh(db, who, now)
    materials.accepting(case_row)
    materials.check_version(case_row, data["version"])
    reviewer = reviewer_role(db, case_row, identifier(data["reviewer"], "核验人"), now, row["category"])
    if reviewer["code"] == row["reviewer"]:
        stale("replacement_same_reviewer", "重新指定须避开原核验人")
    require_clear(db, case_row["code"], row["category"], reviewer["code"])
    item = materials.current(db, case_row["code"], row["category"])
    if item is None:
        stale("missing_material", "请先提交对应材料摘要")
    if db.execute(
        """SELECT 1 FROM permissions WHERE case_id=? AND category=? AND state IN ('issued','viewed')""",
        (case_row["code"], row["category"]),
    ).fetchone():
        stale("permission_open", "当前类别已有待用授权")
    code = identifier(data["permission"], "授权编号")
    end = integer(data["expires"], "授权截止", low=now + 1, high=now + MAX_HOURS * 3600)
    if db.execute("SELECT 1 FROM permissions WHERE code=?", (code,)).fetchone():
        stale("permission_exists", "授权编号已使用")
    db.execute(
        """INSERT INTO permissions(code,case_id,owner,reviewer,office,category,material_revision,
                                   material_digest,issued,expires,state)
           VALUES(?,?,?,?,?,?,?,?,?,?,'issued')""",
        (code, case_row["code"], who.code, reviewer["code"], reviewer["office"], row["category"],
         item["revision"], item["digest"], now, end),
    )
    db.execute("UPDATE conflicts SET replacement=? WHERE code=?", (code, row["code"]))
    db.execute(
        "UPDATE finding_reviews SET state='superseded',updated=? WHERE conflict=? AND state='pending'",
        (now, row["code"]),
    )
    changed = materials.next_version(db, now, case_row["code"])
    audit.log(db, now, who.code, "replacement_assigned", code, cid=case_row["code"],
              offices=(case_row["office"], reviewer["office"]),
              detail={"category": row["category"], "conflict": row["code"]})
    return {"conflict": row["code"], "permission": code, "reviewer": reviewer["code"],
            "category": row["category"], "material_revision": item["revision"],
            "expires": end, "version": changed["version"]}


def index(db, who, now, data):
    fields(data, optional=("after", "limit", "state"))
    limit = integer(data.get("limit", 30), "页长", low=1, high=100)
    after = identifier(data["after"], "游标") if "after" in data else ""
    where, args = [], []
    if "state" in data:
        where.append("state=?")
        args.append(choose(data["state"], CONFLICT_STATES, "线索状态"))
    if who.role == "resident":
        where.append("case_id IN (SELECT code FROM cases WHERE owner=?)")
        args.append(who.code)
    elif who.role == "coordinator":
        where.append("case_id IN (SELECT code FROM cases WHERE office=?)")
        args.append(who.office)
    elif who.role == "auditor":
        where.append("reviewer IN (SELECT code FROM people WHERE office=?)")
        args.append(who.office)
    elif who.role in ROLE_CATEGORY:
        where.append("reviewer=?")
        args.append(who.code)
    else:
        forbidden()
    where.append("code>?")
    args.append(after)
    rows = db.execute(
        f"SELECT * FROM conflicts WHERE {' AND '.join(where)} ORDER BY code LIMIT ?",
        (*args, limit + 1),
    ).fetchall()
    entries = [view(db, who, row) for row in rows[:limit]]
    return {"items": entries, "next_after": entries[-1]["conflict"] if len(rows) > limit else None}


def check_certificate(db, who, now, data):
    fields(data, ("review",), ("affected",))
    code = integer(data["review"], "复核项", low=1, high=2**63 - 1)
    item = db.execute("SELECT * FROM certificate_reviews WHERE seq=?", (code,)).fetchone()
    if item is None:
        missing()
    cert = db.execute("SELECT * FROM certificates WHERE code=?", (item["certificate"],)).fetchone()
    case_row = materials.case(db, cert["case_id"])
    if who.code != case_row["owner"]:
        forbidden()
    identity.require_fresh(db, who, now)
    if item["state"] == "checked":
        return {"review": code, "certificate": cert["code"], "state": "checked",
                "checked": item["checked"], "affected": bool(item["affected"])}
    from .contracts import boolean
    affected = boolean(data["affected"]) if "affected" in data else None
    db.execute(
        "UPDATE certificate_reviews SET state='checked',checked=?,checker=?,affected=? WHERE seq=?",
        (now, who.code, None if affected is None else int(affected), code),
    )
    audit.log(db, now, who.code, "certificate_check_acknowledged", cert["code"], cid=cert["case_id"],
              offices=(cert["office"],),
              detail={"conflict": item["conflict"], "affected": affected})
    return {"review": code, "certificate": cert["code"], "state": "checked",
            "checked": now, "affected": affected}


def review_index(db, who, now, data):
    fields(data, optional=("after", "limit", "state"))
    limit = integer(data.get("limit", 30), "页长", low=1, high=100)
    after = integer(data.get("after", 0), "游标", high=2**63 - 1)
    if who.role == "resident":
        clause, args = "c.owner=?", (who.code,)
    elif who.role in {"coordinator", "auditor"}:
        clause, args = "c.office=?", (who.office,)
    else:
        forbidden()
    extra, arguments = "", [*args, after]
    if "state" in data:
        extra = " AND r.state=?"
        arguments.append(choose(data["state"], {"needs_check", "checked"}, "签章复核状态"))
    rows = db.execute(
        f"""SELECT r.seq,r.certificate,r.conflict,r.state,r.created,r.checked,r.affected,
                   c.case_id,c.cycle,c.issued
            FROM certificate_reviews r JOIN certificates c ON c.code=r.certificate
            WHERE {clause} AND r.seq>?{extra} ORDER BY r.seq LIMIT ?""",
        (*arguments, limit + 1),
    ).fetchall()
    entries = [dict(row) for row in rows[:limit]]
    return {"items": entries, "next_after": entries[-1]["seq"] if len(rows) > limit else None}
