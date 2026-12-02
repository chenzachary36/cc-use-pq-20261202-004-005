"""通过回环入口演示认领、分类核验、补正和签章。"""

from hashlib import sha256
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Thread
import time

from .contracts import Refusal
from .httpd import Server
from .service import Desk
from .store import Store
from .terminal import Client


def fixture():
    offices = [
        ("demo-stall", "合成接访点", "demo-area"),
        ("demo-registry", "合成户籍核验点", "demo-area"),
        ("demo-drawing", "合成图纸核验点", "demo-area"),
        ("demo-safety", "合成结构核验点", "demo-area"),
        ("demo-survey", "合成地点核验点", "demo-area"),
    ]
    members = [
        ("desk-clerk", "demo-stall", "stall"),
        ("desk-coordinator", "demo-stall", "coordinator"),
        ("desk-auditor", "demo-stall", "auditor"),
        ("house-reviewer", "demo-registry", "registrar"),
        ("drawing-reviewer", "demo-drawing", "design_reader"),
        ("backup-drawing", "demo-drawing", "design_reader"),
        ("drawing-auditor", "demo-drawing", "auditor"),
        ("safety-reviewer", "demo-safety", "safety_reader"),
        ("site-reviewer", "demo-survey", "surveyor"),
        ("resident-alpha", None, "resident"),
    ]
    return {
        "offices": [{"code": code, "name": name, "area": area} for code, name, area in offices],
        "people": [{"code": code, "name": f"合成人员 {code}", "role": role, "password": secrets.token_urlsafe(18),
                    **({"office": office} if office else {})} for code, office, role in members],
    }


def material_hash(label):
    return sha256(label.encode("utf-8")).hexdigest()


def ensure(condition, issue):
    if not condition:
        raise RuntimeError(issue)


def confirm_group(now, client, categories, number):
    owner = client["resident-alpha"]
    for kind, reviewer in categories:
        current = owner.call("view-case", "read-version", {"case": "consult-demo"})
        if kind == "drawing" and number == 2:
            text = "更新图样"
        else:
            text = f"合成材料 {kind}"
        document = material_hash(text)
        deposit = owner.call("attach-material", f"deposit-{kind}-{number}", {
            "case": "consult-demo", "version": current["version"], "category": kind, "digest": document,
        })
        permission = f"permit-{kind}-{number}"
        owner.call("grant-review", f"grant-{kind}-{number}", {
            "case": "consult-demo", "version": deposit["version"], "category": kind,
            "reviewer": reviewer, "permission": permission, "expires": now + 960,
        })
        peek = client[reviewer].call("open-review", f"open-{kind}-{number}", {"permission": permission})
        ensure(peek["digest"] == document, "材料披露范围有误")
        client[reviewer].call("enter-finding", f"confirm-{kind}-{number}", {
            "permission": permission, "digest": document, "result": "verified", "reason": "source_confirmed",
        })


def run_workflow(desk, clients, now):
    clerk, owner = clients["desk-clerk"], clients["resident-alpha"]
    auditor, coordinator = clients["desk-auditor"], clients["desk-coordinator"]
    slip = clerk.call("record-consultation", "console-print", {"code": "consult-demo", "topic": "extension"})
    claim = {"consultation": slip["consultation"], "claim_card": slip["claim_card"]}
    consumed = owner.call("claim-consultation", "accept-card", claim)
    ensure(owner.call("claim-consultation", "accept-card", claim) == consumed, "重试未保留认领结果")
    groups = [("household", "house-reviewer"), ("drawing", "drawing-reviewer"), ("safety", "safety-reviewer")]
    confirm_group(now, clients, groups, 1)
    before = owner.call("view-case", "read-before", {"case": consumed["case"]})
    ensure(all(row["status"] == "verified" for row in before["items"]), "首轮材料未全部核验")
    issue = coordinator.call("issue-certificate", "sign-first", {
        "case": consumed["case"], "version": before["version"], "certificate": "first-document",
    })
    ensure(desk.verify(issue)["status"] == "current", "首轮签章无法核对")
    owner.call("reopen-case", "begin-correction", {"case": consumed["case"], "version": before["version"] + 1})
    ensure(desk.verify(issue)["status"] == "historical", "补正后旧公告状态有误")
    confirm_group(now, clients, [("drawing", "drawing-reviewer")], 2)
    after = coordinator.call("view-case", "read-correction", {"case": consumed["case"]})
    ensure(all("digest" not in kind for kind in after["items"]), "协调端看到受控摘要")
    second = coordinator.call("issue-certificate", "sign-second", {
        "case": consumed["case"], "version": after["version"], "certificate": "second-document",
    })
    try:
        clients["safety-reviewer"].call("open-review", "other-field", {"permission": "permit-drawing-2"})
    except Refusal as err:
        ensure(err.code == "forbidden", "跨类别试查结果不符")
    else:
        raise RuntimeError("跨类别读取了未授权材料")
    audits = auditor.call("view-audit", "report-audit", {"limit": 100})
    final = desk.inspect()
    ensure(final["ok"] and desk.verify(second)["status"] == "current", "业务状态或审计链核对失败")
    return {"case": consumed["case"], "current": second["payload"], "old": desk.verify(issue), "integrity": final,
            "visible_audit_entries": len(audits["items"])}


def run_conflict(desk, clients, now, cid):
    """签章后才发现回避：保留已出文件，只登记待核对项并暂停原结论。"""
    owner, coordinator = clients["resident-alpha"], clients["desk-coordinator"]
    owner.call("reopen-case", "review-again", {
        "case": cid, "version": owner.call("view-case", "read-before-review", {"case": cid})["version"],
    })
    clue = owner.call("declare-conflict", "declare-recusal", {
        "case": cid, "category": "drawing", "reason": "close_relationship",
    })
    ensure(clue["signing_order"] == "signed_before_review", "签章交会顺序识别有误")
    ensure(clue["certificates_marked"], "已出签章未进入核对清单")
    try:
        coordinator.call("issue-certificate", "sign-blocked", {
            "case": cid, "version": owner.call("view-case", "read-locked", {"case": cid})["version"],
            "certificate": "blocked-document",
        })
    except Refusal as err:
        ensure(err.code == "certificate_check_required", "待复核签章未被拦截")
    else:
        raise RuntimeError("待复核签章进入了新签章")
    coordinator.call("review-conflict", "coordinator-recusal", {
        "conflict": clue["conflict"], "decision": "confirmed", "reason": "close_relationship",
    })
    settled = clients["drawing-auditor"].call("review-conflict", "auditor-recusal", {
        "conflict": clue["conflict"], "decision": "confirmed", "reason": "close_relationship",
    })
    ensure(settled["state"] == "confirmed" and settled["replacement_required"], "双人核对未形成一致决定")
    case_row = owner.call("view-case", "read-reassign", {"case": cid})
    assigned = owner.call("reassign-review", "assign-replacement", {
        "conflict": clue["conflict"], "version": case_row["version"], "reviewer": "backup-drawing",
        "permission": "permit-replacement", "expires": now + 960,
    })
    clients["backup-drawing"].call("open-review", "open-replacement", {"permission": assigned["permission"]})
    clients["backup-drawing"].call("enter-finding", "confirm-replacement", {
        "permission": assigned["permission"], "digest": material_hash("更新图样"),
        "result": "verified", "reason": "source_confirmed",
    })
    checks = owner.call("list-certificate-reviews", "list-unchecked", {"state": "needs_check"})["items"]
    for item in checks:
        owner.call("acknowledge-certificate-review", f"check-{item['seq']}",
                   {"review": item["seq"], "affected": True})
    return {"conflict": clue["conflict"], "replacement": assigned["permission"],
            "checks": checks,
            "after_check": owner.call("list-certificate-reviews", "list-checked", {})["items"]}


def run():
    with TemporaryDirectory(prefix="marketdesk-demo-") as path:
        database = Store(Path(path) / "demo.sqlite3")
        database.initialize()
        fixed = int(time.time())
        service = Desk(database, secrets.token_bytes(32), lambda: fixed)
        manifest = fixture()
        service.import_registry(manifest)
        with Server(0, service) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            try:
                clients = {}
                for person in manifest["people"]:
                    response = Client(server.server_port).post("/v1/session", {
                        "code": person["code"], "password": person["password"],
                    })
                    client = Client(server.server_port, response["session"])
                    client.post("/v1/recheck", {"password": person["password"]})
                    clients[person["code"]] = client
                result = run_workflow(service, clients, fixed)
                conflict = run_conflict(service, clients, fixed, result["case"])
                final = service.inspect()
                ensure(final["ok"], "回避处理后的审计链核对失败")
                return result | {"conflict": conflict, "integrity_after_conflict": final}
            finally:
                server.shutdown()
                thread.join(timeout=3)
