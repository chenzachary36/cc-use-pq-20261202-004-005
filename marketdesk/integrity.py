"""离线对账签章、材料和实际授权事实。"""

import json

from . import audit, certificates, consultations, identity, materials
from .contracts import CHECKLISTS, HEX


def scan_permits(db):
    for grant in db.execute("SELECT * FROM permissions ORDER BY code"):
        active = grant["state"] in {"viewed", "issued"}
        row = materials.case(db, grant["case_id"])
        found = db.execute("SELECT * FROM findings WHERE permission=?", (grant["code"],)).fetchone()
        if grant["owner"] != row["owner"]:
            yield "permission_subject", grant["code"]
        if active:
            latest = materials.current(db, row["code"], grant["category"])
            if latest is None or latest["revision"] != grant["material_revision"] or row["state"] != "collecting":
                yield "permission_current_material", grant["code"]
        if (grant["state"] == "used") != bool(found):
            yield "permission_consumption", grant["code"]
        if found:
            expected = (grant["reviewer"], grant["office"], grant["material_digest"], grant["material_revision"])
            actual = (found["reviewer"], found["office"], found["digest"], found["material_revision"])
            if expected != actual or grant["opened"] is None or not grant["opened"] <= found["decided"] < grant["expires"]:
                yield "finding_authority", grant["code"]


def scan_cases(db, key):
    for consult in db.execute("SELECT * FROM consultations ORDER BY code"):
        row = db.execute("SELECT * FROM cases WHERE code=?", (consult["code"],)).fetchone()
        if bool(row) != (consult["state"] == "claimed"):
            yield "claim_state", consult["code"]
        if row and consult["claimed_by"] != row["owner"]:
            yield "claim_owner", consult["code"]
        if (consult["state"] == "open") != bool(consult["card_hash"]):
            yield "claim_card_state", consult["code"]
        if consult["state"] == "open":
            expected = identity.hash_token(consultations.card_for(key, consult["code"], consult["card_generation"]))
            if expected != consult["card_hash"]:
                yield "claim_key", consult["code"]
        if row and row["state"] == "certified":
            frozen = db.execute(
                "SELECT 1 FROM certificates WHERE case_id=? AND cycle=? AND case_version=?",
                (row["code"], row["cycle"], row["version"]),
            ).fetchone()
            if not frozen:
                yield "case_certificate", row["code"]


def scan_conflicts(db):
    for row in db.execute("SELECT * FROM conflicts ORDER BY code"):
        by_code = {item["code"]: item for item in db.execute(
            "SELECT code,office FROM people WHERE code IN (?,?)", (row["reviewer"], row["reporter"]),
        )}
        case_row = db.execute("SELECT * FROM cases WHERE code=?", (row["case_id"],)).fetchone()
        if case_row is None or row["category"] not in CHECKLISTS[case_row["topic"]]:
            yield "conflict_scope", row["code"]
        if row["reporter"] not in by_code or row["reviewer"] not in by_code:
            yield "conflict_participant", row["code"]
        votes = db.execute(
            "SELECT role,decision FROM conflict_votes WHERE conflict=? ORDER BY role", (row["code"],)
        ).fetchall()
        if len(votes) > 2 or len({vote["role"] for vote in votes}) != len(votes):
            yield "conflict_votes", row["code"]
        if row["state"] in {"confirmed", "declined"}:
            if row["resolved"] is None or len(votes) != 2 or len({vote["decision"] for vote in votes}) != 1:
                yield "conflict_decision", row["code"]
            elif votes[0]["decision"] != row["decision"]:
                yield "conflict_decision", row["code"]
        if row["state"] == "open" and row["resolved"] is not None:
            yield "conflict_open_resolved", row["code"]
        if row["state"] == "declined" and db.execute(
            "SELECT 1 FROM finding_reviews WHERE conflict=? AND state='pending'", (row["code"],)
        ).fetchone():
            yield "conflict_cleared_findings", row["code"]
        if row["replacement"]:
            if not db.execute(
                """SELECT 1 FROM permissions p WHERE p.code=? AND p.case_id=? AND p.category=?
                   AND p.reviewer<>? AND p.state IN ('issued','viewed','used')""",
                (row["replacement"], row["case_id"], row["category"], row["reviewer"]),
            ).fetchone():
                yield "conflict_replacement", row["code"]
    for item in db.execute("SELECT * FROM finding_reviews ORDER BY finding,conflict"):
        finding = db.execute("SELECT * FROM findings WHERE seq=?", (item["finding"],)).fetchone()
        conflict = db.execute("SELECT * FROM conflicts WHERE code=?", (item["conflict"],)).fetchone()
        if (finding is None or conflict is None or finding["case_id"] != conflict["case_id"]
                or finding["category"] != conflict["category"] or finding["reviewer"] != conflict["reviewer"]):
            yield "finding_review_scope", str(item["finding"])
    for item in db.execute("SELECT * FROM certificate_reviews ORDER BY seq"):
        cert = db.execute("SELECT * FROM certificates WHERE code=?", (item["certificate"],)).fetchone()
        conflict = db.execute("SELECT * FROM conflicts WHERE code=?", (item["conflict"],)).fetchone()
        if cert is None or conflict is None or cert["case_id"] != conflict["case_id"]:
            yield "certificate_review_scope", str(item["seq"])


def scan_certificates(db, key):
    for row in db.execute("SELECT * FROM certificates ORDER BY seq"):
        try:
            body = json.loads(row["payload"])
            reported = certificate_references(db, row, body)
        except (KeyError, ValueError, TypeError):
            yield "certificate_format", row["code"]
            continue
        if certificates.signature(key, body) != row["signature"]:
            yield "certificate_signature", row["code"]
        if not reported:
            yield "certificate_evidence", row["code"]


def certificate_references(db, row, body):
    if (body["case"] != row["case_id"] or body["cycle"] != row["cycle"]
            or body["certificate"] != row["code"] or body["case_version"] != row["case_version"]
            or body["office"] != row["office"]):
        return False
    categories = set()
    for action in body["checks"]:
        found = db.execute("SELECT * FROM findings WHERE seq=?", (action["finding"],)).fetchone()
        if (not found or found["result"] != "verified" or found["case_id"] != row["case_id"]
                or found["category"] != action["category"] or found["material_revision"] != action["revision"]
                or found["decided"] > row["issued"] or action["category"] in categories):
            return False
        categories.add(action["category"])
    return categories == CHECKLISTS[body["topic"]]


def inspect(db, key):
    chain = audit.inspect(db)
    physical = db.execute("PRAGMA integrity_check(1)").fetchone()[0] == "ok"
    references = db.execute("PRAGMA foreign_key_check").fetchone() is None
    failures = []
    checks = () if not physical or not references else (
        scan_cases(db, key), scan_card_updates(db), scan_versions(db),
        scan_permits(db), scan_certificates(db, key), scan_conflicts(db),
    )
    for section in checks:
        for check, identifier in section:
            failures.append({"check": check, "record": identifier})
            if len(failures) >= 40:
                break
        if len(failures) >= 40:
            break
    counts = {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in
              ("consultations", "cases", "permissions", "findings", "certificates")}
    return {"ok": physical and references and chain["valid"] and not failures, "audit": chain,
            "database": physical, "references": references, "issues": failures, "counts": counts}


def scan_card_updates(db):
    for consultation in db.execute("SELECT * FROM consultations ORDER BY code"):
        history = list(db.execute(
            """SELECT c.* FROM card_updates c WHERE c.consultation=? ORDER BY c.generation""",
            (consultation["code"],),
        ))
        if consultation["card_generation"] != consultation["topic_revision"]:
            yield "card_topic_revision", consultation["code"]
        if len(history) != consultation["card_generation"] - 1:
            yield "card_history_size", consultation["code"]
        for generation, row in enumerate(history, 2):
            if row["generation"] != generation or not HEX.fullmatch(row["previous_card_hash"]):
                yield "card_history_record", consultation["code"]
                break
        if history and history[-1]["topic"] != consultation["topic"]:
            yield "card_history_topic", consultation["code"]


def scan_versions(db):
    for group in db.execute("SELECT DISTINCT case_id,category FROM material ORDER BY case_id,category"):
        cid, category = group["case_id"], group["category"]
        row = materials.case(db, cid)
        if category not in CHECKLISTS[row["topic"]]:
            yield "material_category", cid
        history = db.execute(
            """SELECT * FROM material WHERE case_id=? AND category=? ORDER BY revision""",
            (cid, category),
        ).fetchall()
        for expected, item in enumerate(history, 1):
            if item["revision"] != expected or not HEX.fullmatch(item["digest"]):
                yield "material_revision", cid
                break
            if expected == len(history):
                if item["retired"] is not None:
                    yield "material_current", cid
            else:
                next_item = history[expected]
                if item["retired"] is None or not item["deposited"] <= item["retired"] <= next_item["deposited"]:
                    yield "material_transition", cid
    for link in db.execute(
        """SELECT p.code,p.material_digest AS original,m.digest AS revision_digest
           FROM permissions p JOIN material m
            ON m.case_id=p.case_id AND m.category=p.category AND m.revision=p.material_revision
           ORDER BY p.code""",
    ):
        if link["original"] != link["revision_digest"]:
            yield "permission_digest", link["code"]
