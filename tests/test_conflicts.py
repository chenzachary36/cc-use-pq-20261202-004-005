"""核对按办件范围的回避、双人复核、重新核验和签章交会。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from marketdesk.contracts import Refusal
from support import CASE, ORIGINAL, REPLACEMENT, Scenario

SECOND = "second-application"
REASON = "close_relationship"
PERMIT = "permit-drawing-" + CASE


class Conflicts(Scenario):
    def prepare(self, cid=CASE, owner="resident-alpha", kind="drawing",
                reviewer="drawing-reviewer", doc=ORIGINAL, permit=None):
        """提交材料并派出一项待用授权，返回授权编号。"""
        permit = permit or f"permit-{kind}-{cid}"
        if owner == "resident-alpha":
            self.attach(kind, doc, cid)
        else:
            self.action(owner, "attach-material", {
                "case": cid, "category": kind, "version": self.state(owner, cid)["version"], "digest": doc,
            })
        self.action(owner, "grant-review", {
            "case": cid, "category": kind, "version": self.state(owner, cid)["version"],
            "reviewer": reviewer, "permission": permit, "expires": self.clock() + 7200,
        })
        return permit

    def finish(self, cid=CASE, owner="resident-alpha", kind="drawing",
               reviewer="drawing-reviewer", doc=ORIGINAL, permit=None):
        """打开授权并提交核验通过结论。"""
        permit = permit or f"permit-{kind}-{cid}"
        self.action(reviewer, "open-review", {"permission": permit})
        self.action(reviewer, "enter-finding", {
            "permission": permit, "digest": doc, "result": "verified", "reason": "source_confirmed",
        })
        return permit

    def fill_all(self, cid=CASE, owner="resident-alpha"):
        for kind, reviewer in (("household", "house-reviewer"), ("drawing", "drawing-reviewer"),
                               ("safety", "safety-reviewer")):
            self.prepare(cid, owner, kind, reviewer)
            self.finish(cid, owner, kind, reviewer)

    def seal_all(self, cid=CASE, owner="resident-alpha", certificate="cert-first"):
        self.fill_all(cid, owner)
        return self.action("desk-coordinator", "issue-certificate", {
            "case": cid, "version": self.state(owner, cid)["version"], "certificate": certificate,
        })

    def declare(self, who="resident-alpha", cid=CASE, kind="drawing", reason=REASON):
        return self.action(who, "declare-conflict", {"case": cid, "category": kind, "reason": reason})

    def resolve(self, who, code, decision="confirmed", reason=REASON):
        return self.action(who, "review-conflict", {
            "conflict": code, "decision": decision, "reason": reason,
        })

    def second_case(self):
        card = self.card(SECOND)
        return self.action("resident-beta", "claim-consultation", {
            "consultation": SECOND, "claim_card": card["claim_card"],
        })

    def only_conflict(self):
        return self.action("resident-alpha", "list-conflicts", {})["items"][0]["conflict"]

    def refused(self, who, action, data, code="conflict_review_required"):
        with self.assertRaises(Refusal) as captured:
            self.action(who, action, data)
        self.assertEqual(captured.exception.code, code)
        return captured.exception

    def test_conflict_scope_leaves_the_other_application_untouched(self):
        self.claim()
        self.second_case()
        self.fill_all()
        self.fill_all(SECOND, "resident-beta")
        other_permit = f"permit-drawing-{SECOND}-b"
        self.prepare(SECOND, "resident-beta", "drawing", "drawing-reviewer", REPLACEMENT,
                     permit=other_permit)

        clue = self.declare()
        self.assertEqual(clue["case"], CASE)
        self.assertEqual(clue["state"], "open")
        self.assertEqual(clue["reviewer"], "drawing-reviewer")
        self.assertEqual(clue["signing_order"], "review_before_signing")
        self.assertEqual(clue["certificates_marked"], [])
        self.assertEqual(clue["ended_permissions"], [])
        self.assertEqual(len(clue["paused_findings"]), 1)
        self.refused("resident-alpha", "grant-review", {
            "case": CASE, "category": "drawing", "version": self.state()["version"],
            "reviewer": "drawing-reviewer", "permission": "permit-round-two",
            "expires": self.clock() + 7200,
        })

        self.refused("resident-alpha", "reassign-review", {
            "conflict": clue["conflict"], "version": self.state()["version"],
            "reviewer": "backup-drawing", "permission": "permit-late",
            "expires": self.clock() + 7200,
        }, "conflict_unconfirmed")
        self.refused("drawing-reviewer", "enter-finding", {
            "permission": PERMIT, "digest": ORIGINAL, "result": "verified", "reason": "source_confirmed",
        }, "permission_unavailable")
        self.refused("desk-coordinator", "issue-certificate", {
            "case": CASE, "version": self.state()["version"], "certificate": "cert-blocked",
        })

        # 同一核验员在另一件申请中的待用授权没有受影响，仍可办理。
        opened = self.action("drawing-reviewer", "open-review", {"permission": other_permit})
        self.assertEqual(opened["digest"], REPLACEMENT)
        self.assertEqual(self.action("drawing-reviewer", "enter-finding", {
            "permission": other_permit, "digest": REPLACEMENT,
            "result": "verified", "reason": "source_confirmed",
        })["result"], "verified")
        self.assertTrue(all(
            item["status"] == "verified" for item in self.state("resident-beta", SECOND)["items"]
        ))
        self.assertTrue(self.desk.inspect()["ok"])

    def test_confirmed_recusal_needs_both_reviewers_and_keeps_old_finding(self):
        self.claim()
        self.prepare()
        self.finish()
        clue = self.declare()
        self.assertEqual(clue["paused_findings"], [1])

        first = self.resolve("desk-coordinator", clue["conflict"])
        self.assertEqual(first["state"], "open")
        self.assertEqual(first["awaiting"], ["auditor"])
        self.refused("drawing-auditor", "review-conflict", {
            "conflict": clue["conflict"], "decision": "confirmed", "reason": "financial_interest",
        }, "conflict_reason")
        self.refused("desk-auditor", "review-conflict", {
            "conflict": clue["conflict"], "decision": "confirmed", "reason": REASON,
        }, "forbidden")
        self.refused("desk-coordinator", "review-conflict", {
            "conflict": clue["conflict"], "decision": "confirmed", "reason": REASON,
        }, "conflict_vote_exists")

        settled = self.resolve("drawing-auditor", clue["conflict"])
        self.assertEqual(settled["state"], "confirmed")
        self.assertTrue(settled["replacement_required"])
        self.refused("desk-coordinator", "review-conflict", {
            "conflict": clue["conflict"], "decision": "confirmed", "reason": REASON,
        }, "conflict_resolved")

        self.refused("resident-alpha", "reassign-review", {
            "conflict": clue["conflict"], "version": self.state()["version"],
            "reviewer": "drawing-reviewer", "permission": "permit-replacement",
            "expires": self.clock() + 7200,
        }, "replacement_same_reviewer")
        assigned = self.action("resident-alpha", "reassign-review", {
            "conflict": clue["conflict"], "version": self.state()["version"],
            "reviewer": "backup-drawing", "permission": "permit-replacement",
            "expires": self.clock() + 7200,
        })
        self.assertEqual(assigned["reviewer"], "backup-drawing")
        self.assertEqual(assigned["material_revision"], 1)
        self.refused("resident-alpha", "reassign-review", {
            "conflict": clue["conflict"], "version": self.state()["version"],
            "reviewer": "backup-drawing", "permission": "permit-replacement-2",
            "expires": self.clock() + 7200,
        }, "replacement_exists")

        history = self.action("resident-alpha", "list-findings", {"case": CASE})["items"]
        self.assertEqual(history[0]["reviewer"], "drawing-reviewer")
        self.assertEqual(history[0]["result"], "verified")
        self.refused("drawing-reviewer", "open-review", {"permission": PERMIT}, "permission_unavailable")
        self.action("backup-drawing", "open-review", {"permission": "permit-replacement"})
        self.action("backup-drawing", "enter-finding", {
            "permission": "permit-replacement", "digest": ORIGINAL,
            "result": "verified", "reason": "source_confirmed",
        })
        for kind, reviewer in (("household", "house-reviewer"), ("safety", "safety-reviewer")):
            self.prepare(kind=kind, reviewer=reviewer)
            self.finish(kind=kind, reviewer=reviewer)
        certificate = self.release()
        self.assertTrue(self.desk.verify(certificate)["valid"])
        final = self.action("resident-alpha", "list-findings", {"case": CASE})["items"]
        self.assertEqual([item["reviewer"] for item in final],
                         ["drawing-reviewer", "backup-drawing", "house-reviewer", "safety-reviewer"])
        self.assertEqual(final[0]["material_revision"], 1)
        self.assertEqual(final[1]["material_revision"], 1)
        with self.database.transaction() as db:
            states = {row["state"] for row in db.execute("SELECT state FROM finding_reviews")}
        self.assertEqual(states, {"superseded"})
        self.assertTrue(self.desk.inspect()["ok"])

    def test_declined_clue_resumes_finding_but_never_revives_reading(self):
        self.claim()
        self.prepare()
        self.finish()
        safety = self.prepare(kind="safety", reviewer="safety-reviewer")
        self.action("safety-reviewer", "open-review", {"permission": safety})
        clue = self.declare()
        states = {item["permission"]: item["state"]
                  for item in self.action("resident-alpha", "list-permissions", {"case": CASE})["items"]}
        self.assertEqual(states[safety], "viewed")

        self.resolve("desk-coordinator", clue["conflict"], "declined")
        settled = self.resolve("drawing-auditor", clue["conflict"], "declined")
        self.assertEqual(settled["state"], "declined")
        self.assertEqual(settled["resumed_findings"], [1])
        self.assertFalse(settled["replacement_required"])
        # 已结束的读取授权不因“无需回避”而复活。
        self.refused("drawing-reviewer", "open-review", {"permission": PERMIT}, "permission_unavailable")
        drawing = next(item for item in self.state()["items"] if item["category"] == "drawing")
        self.assertEqual(drawing["status"], "verified")
        self.assertTrue(self.desk.inspect()["ok"])

    def test_disagreement_leaves_clue_disputed_and_sealing_blocked(self):
        self.claim()
        self.fill_all()
        clue = self.declare()
        self.resolve("desk-coordinator", clue["conflict"], "confirmed")
        outcome = self.resolve("drawing-auditor", clue["conflict"], "declined")
        self.assertEqual(outcome["state"], "disputed")
        self.assertEqual(outcome["awaiting"], ["coordinator", "auditor"])
        revised = self.resolve("desk-coordinator", clue["conflict"], "declined")
        self.assertEqual(revised["state"], "declined")
        self.assertEqual(revised["resumed_findings"], [2])
        self.refused("desk-coordinator", "review-conflict", {
            "conflict": clue["conflict"], "decision": "declined", "reason": REASON,
        }, "conflict_resolved")
        # 一致否决后原结论恢复可信，签章可以照常办理。
        self.assertTrue(self.release("cert-after-decline"))
        self.assertTrue(self.desk.inspect()["ok"])

    def test_signature_finished_before_discovery_is_flagged_not_rewritten(self):
        self.claim()
        certificate = self.seal_all()
        frozen = dict(certificate)
        clue = self.declare()
        self.assertEqual(clue["signing_order"], "signed_before_review")
        self.assertEqual(clue["certificates_marked"], ["cert-first"])
        marked = self.action("resident-alpha", "list-certificate-reviews", {})["items"]
        self.assertEqual([item["state"] for item in marked], ["needs_check"])
        self.assertEqual(self.desk.verify(frozen)["status"], "current")
        self.assertEqual(frozen["payload"], self.action(
            "resident-alpha", "view-certificate", {"certificate": "cert-first"},
        )["payload"])
        self.refused("desk-coordinator", "issue-certificate", {
            "case": CASE, "version": self.state()["version"], "certificate": "cert-second",
        }, "case_locked")
        self.action("resident-alpha", "reopen-case", {"case": CASE, "version": self.state()["version"]})
        self.refused("desk-coordinator", "issue-certificate", {
            "case": CASE, "version": self.state()["version"], "certificate": "cert-second",
        }, "certificate_check_required")
        self.refused("resident-beta", "acknowledge-certificate-review", {"review": marked[0]["seq"]},
                     "forbidden")
        self.action("resident-alpha", "acknowledge-certificate-review",
                   {"review": marked[0]["seq"], "affected": False})
        reviewed = self.action("resident-alpha", "list-certificate-reviews", {})["items"]
        self.assertEqual(reviewed[0]["state"], "checked")
        self.assertEqual(reviewed[0]["affected"], 0)
        self.assertEqual(self.action("resident-alpha", "acknowledge-certificate-review",
                                     {"review": marked[0]["seq"]})["affected"], False)
        self.assertEqual(self.desk.verify(certificate)["status"], "historical")
        self.assertTrue(self.desk.verify(certificate)["valid"])
        self.assertTrue(self.desk.inspect()["ok"])

    def test_declaration_and_signing_are_serialized_into_two_consistent_outcomes(self):
        self.claim()
        self.fill_all()
        ready = Barrier(2)

        def perform(action):
            ready.wait(timeout=3)
            try:
                return action()
            except Refusal as exc:
                return exc.code

        signing = lambda: self.release("cert-concurrent")
        declaring = lambda: self.declare()
        with ThreadPoolExecutor(2) as threads:
            issue = threads.submit(perform, signing)
            clue = threads.submit(perform, declaring)
            first, second = issue.result(), clue.result()

        if isinstance(first, dict):
            self.assertEqual(second["signing_order"], "signed_before_review")
            self.assertEqual(second["certificates_marked"], ["cert-concurrent"])
            self.assertEqual(self.desk.verify(first)["status"], "current")
        else:
            self.assertEqual(first, "conflict_review_required")
            self.assertEqual(second["signing_order"], "review_before_signing")
            self.assertEqual(second["certificates_marked"], [])
            self.assertEqual(self.desk.inspect()["counts"]["certificates"], 0)
        self.assertTrue(self.desk.inspect()["ok"])

    def test_conflict_views_do_not_expose_relationship_or_unrelated_material(self):
        self.claim()
        self.prepare()
        self.finish()
        self.prepare(kind="safety", reviewer="safety-reviewer")
        self.finish(kind="safety", reviewer="safety-reviewer")
        clue = self.declare()
        identifier = clue["conflict"]

        self.assertEqual(self.action("safety-reviewer", "list-conflicts", {})["items"], [])
        self.refused("safety-reviewer", "view-conflict", {"conflict": identifier}, "not_found")
        self.refused("neighbor-coordinator", "view-conflict", {"conflict": identifier}, "not_found")
        self.assertEqual(self.action("neighbor-coordinator", "list-conflicts", {})["items"], [])
        self.refused("resident-beta", "view-conflict", {"conflict": identifier}, "not_found")
        self.refused("desk-clerk", "list-conflicts", {}, "forbidden")

        own = self.action("drawing-reviewer", "view-conflict", {"conflict": identifier})
        self.assertEqual(own["reviewer"], "drawing-reviewer")
        self.assertEqual(own["reason"], REASON)
        self.assertNotIn("decisions", own)
        resident = self.action("resident-alpha", "view-conflict", {"conflict": identifier})
        self.assertNotIn("decisions", resident)
        coordinator = self.action("desk-coordinator", "view-conflict", {"conflict": identifier})
        self.assertEqual(coordinator["decisions"], [])
        auditor = self.action("drawing-auditor", "view-conflict", {"conflict": identifier})
        self.assertEqual(auditor["decisions"], [])

        timeline = self.action("desk-coordinator", "case-timeline", {"case": CASE})["items"]
        declared = next(item for item in timeline if item["action"] == "conflict_declared")
        self.assertNotIn("reason", declared["details"])
        reviewer_timeline = self.action("drawing-reviewer", "case-timeline", {"case": CASE})["items"]
        self.assertTrue(reviewer_timeline)
        self.assertTrue(all(REASON not in str(item["details"]) for item in reviewer_timeline))
        self.assertTrue(all(
            item["subject"] == PERMIT or item["action"].startswith("conflict")
            for item in reviewer_timeline
        ))
        audit_entries = self.action("desk-auditor", "view-audit", {"limit": 100})["items"]
        self.assertTrue(all(REASON not in str(item["details"]) for item in audit_entries))

    def test_replay_and_duplicate_declaration_are_stable(self):
        self.claim()
        self.prepare()
        body = {"case": CASE, "category": "drawing", "reason": REASON}
        first = self.action("resident-alpha", "declare-conflict", body, "declare-fixed")
        self.assertEqual(self.action("resident-alpha", "declare-conflict", body, "declare-fixed"), first)
        self.refused("resident-alpha", "declare-conflict", body, "conflict_open")
        self.refused("drawing-reviewer", "declare-conflict", body, "conflict_open")
        self.refused("safety-reviewer", "declare-conflict", body, "forbidden")
        self.refused("resident-alpha", "declare-conflict", {
            "case": CASE, "category": "drawing", "reason": "unlisted_reason",
        }, "choice")
        self.refused("resident-beta", "declare-conflict", body, "forbidden")

    def test_resident_can_name_the_specific_permission_when_reviewers_differ(self):
        self.claim()
        self.prepare()
        self.finish()
        self.attach("drawing", REPLACEMENT)
        self.grant("drawing", "backup-drawing", "permit-drawing-other")
        self.action("backup-drawing", "open-review", {"permission": "permit-drawing-other"})
        self.action("backup-drawing", "enter-finding", {
            "permission": "permit-drawing-other", "digest": REPLACEMENT,
            "result": "verified", "reason": "source_confirmed",
        })
        self.refused("resident-alpha", "declare-conflict", {
            "case": CASE, "category": "drawing", "reason": REASON,
        }, "reviewer_ambiguous")
        clue = self.action("resident-alpha", "declare-conflict", {
            "case": CASE, "category": "drawing", "reason": REASON,
            "permission": "permit-drawing-other",
        })
        self.assertEqual(clue["reviewer"], "backup-drawing")
        self.assertEqual(clue["paused_findings"], [2])
        self.refused("resident-alpha", "declare-conflict", {
            "case": CASE, "category": "drawing", "reason": REASON, "permission": "permit-missing",
        }, "not_found")
        self.assertTrue(self.desk.inspect()["ok"])

    def test_material_replacement_does_not_clear_pending_conflict(self):
        self.claim()
        self.prepare()
        self.finish()
        self.declare()
        changed = self.attach("drawing", REPLACEMENT)
        self.assertEqual(changed["material_revision"], 2)
        self.refused("desk-coordinator", "issue-certificate", {
            "case": CASE, "version": self.state()["version"], "certificate": "cert",
        })
        drawing = next(item for item in self.state()["items"] if item["category"] == "drawing")
        self.assertEqual(drawing["status"], "conflicting")
        self.assertTrue(self.desk.inspect()["ok"])

    def test_confirmed_scope_stays_closed_until_a_new_conclusion_arrives(self):
        self.claim()
        self.prepare()
        self.finish()
        clue = self.declare()
        self.resolve("desk-coordinator", clue["conflict"])
        self.resolve("drawing-auditor", clue["conflict"])
        self.attach("drawing", REPLACEMENT)
        drawing = next(item for item in self.state()["items"] if item["category"] == "drawing")
        self.assertEqual(drawing["status"], "conflicting")
        self.action("resident-alpha", "reassign-review", {
            "conflict": clue["conflict"], "version": self.state()["version"],
            "reviewer": "backup-drawing", "permission": "permit-new-version",
            "expires": self.clock() + 7200,
        })
        drawing = next(item for item in self.state()["items"] if item["category"] == "drawing")
        self.assertEqual(drawing["status"], "conflicting")
        self.action("backup-drawing", "open-review", {"permission": "permit-new-version"})
        self.action("backup-drawing", "enter-finding", {
            "permission": "permit-new-version", "digest": REPLACEMENT,
            "result": "verified", "reason": "source_confirmed",
        })
        drawing = next(item for item in self.state()["items"] if item["category"] == "drawing")
        self.assertEqual(drawing["status"], "verified")
        self.assertTrue(self.desk.inspect()["ok"])
