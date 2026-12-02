"""用两个合成片区核对跨片区转介、受限查阅、历史结论引用和临界出证。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import unittest

from marketdesk.contracts import Refusal
from marketdesk.service import Desk
from marketdesk.store import Store
from support import Clock


def digest(label):
    from hashlib import sha256
    return sha256(label.encode("utf-8")).hexdigest()


class TwoAreaScenario(unittest.TestCase):
    """east 片区可核验住户/地点/安全；west 片区只有住户与安全岗位，缺地点核验范围。"""

    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.database = Store(Path(workspace.name) / "referral.sqlite3")
        self.database.initialize()
        self.clock = Clock()
        self.key = secrets.token_bytes(32)
        self.desk = Desk(self.database, self.key, self.clock)
        offices = [
            ("east-stall", "东片接访站", "east-area"),
            ("east-household", "东片户籍点", "east-area"),
            ("east-survey", "东片地点点", "east-area"),
            ("east-safety", "东片安全点", "east-area"),
            ("west-stall", "西片接访站", "west-area"),
            ("west-household", "西片户籍点", "west-area"),
            ("west-safety", "西片安全点", "west-area"),
        ]
        people = [
            ("east-clerk", "stall", "east-stall"), ("east-coord", "coordinator", "east-stall"),
            ("east-audit", "auditor", "east-stall"), ("east-house", "registrar", "east-household"),
            ("east-site", "surveyor", "east-survey"), ("east-safe", "safety_reader", "east-safety"),
            ("west-clerk", "stall", "west-stall"), ("west-coord", "coordinator", "west-stall"),
            ("west-audit", "auditor", "west-stall"), ("west-house", "registrar", "west-household"),
            ("west-safe", "safety_reader", "west-safety"),
            ("resident-rina", "resident", None),
        ]
        self.passwords = {}
        manifest = {"offices": [{"code": c, "name": n, "area": a} for c, n, a in offices], "people": []}
        for code, role, unit in people:
            password = secrets.token_urlsafe(20)
            self.passwords[code] = password
            entry = {"code": code, "name": "合成人员 " + code, "role": role, "password": password}
            if unit:
                entry["office"] = unit
            manifest["people"].append(entry)
        self.desk.import_registry(manifest)
        self.tokens = {}
        self.case = "rina-application"

    def token(self, member):
        if member not in self.tokens:
            sign = self.desk.signin({"code": member, "password": self.passwords[member]})
            self.desk.recheck(sign["session"], {"password": self.passwords[member]})
            self.tokens[member] = sign["session"]
        return self.tokens[member]

    def action(self, member, name, data, request=None):
        return self.desk.invoke(self.token(member), {
            "action": name, "request": request or "req-" + secrets.token_hex(12), "body": data,
        })

    def error(self, code, handler, *args, **kwargs):
        with self.assertRaises(Refusal) as captured:
            handler(*args, **kwargs)
        self.assertEqual(captured.exception.code, code)
        return captured.exception

    def claim(self, topic="rebuild"):
        card = self.action("east-clerk", "record-consultation", {"code": self.case, "topic": topic})
        return self.action("resident-rina", "claim-consultation",
                           {"consultation": self.case, "claim_card": card["claim_card"]})

    def state(self, who="resident-rina"):
        return self.action(who, "view-case", {"case": self.case})

    def complete(self, category, reviewer, doc, permit):
        self.action("resident-rina", "attach-material", {
            "case": self.case, "version": self.state()["version"], "category": category, "digest": doc,
        })
        self.action("resident-rina", "grant-review", {
            "case": self.case, "version": self.state()["version"], "category": category,
            "reviewer": reviewer, "permission": permit, "expires": self.clock() + 7200,
        })
        self.action(reviewer, "open-review", {"permission": permit})
        return self.action(reviewer, "enter-finding", {
            "permission": permit, "digest": doc, "result": "verified", "reason": "source_confirmed",
        })

    def findings(self):
        rows = self.action("resident-rina", "list-findings", {"case": self.case})["items"]
        return {row["category"]: row["seq"] for row in rows}

    def refer(self, code="ref-east-west", expires=None):
        return self.action("resident-rina", "request-referral", {
            "case": self.case, "target_office": "west-stall", "referral": code,
            "expires": expires or self.clock() + 3600,
        })

    def out(self, code="ref-east-west", **overrides):
        body = {"referral": code, "case": self.case, "target_office": "west-stall", "cycle": 1}
        body.update(overrides)
        return self.action("east-coord", "confirm-referral-out", body)

    def incoming(self, code="ref-east-west", **overrides):
        body = {"referral": code, "case": self.case, "target_office": "west-stall", "cycle": 1}
        body.update(overrides)
        return self.action("west-coord", "confirm-referral-in", body)


class ReferralFlow(TwoAreaScenario):
    def test_full_transfer_keeps_facts_and_rebuilds_authority_in_target_area(self):
        self.claim()
        household = digest("住户材料")
        safety = digest("安全材料")
        site = digest("地点材料")
        self.complete("household", "east-house", household, "permit-east-house")
        self.complete("safety", "east-safe", safety, "permit-east-safe")
        self.complete("site", "east-site", site, "permit-east-site")
        requested = self.refer()
        self.assertEqual(requested["state"], "requested")
        self.assertNotIn("digest", str(requested))

        # 目标站接收前只看到业务类别、待核验项和有效期，摘要仍归原授权范围。
        preview = self.action("west-coord", "view-referral", {"referral": "ref-east-west"})
        self.assertEqual(preview["topic"], "rebuild")
        self.assertEqual(preview["pending_items"], [])
        self.assertTrue(preview["requested"] < preview["expires"])
        self.assertNotIn("case_version", preview)
        self.assertNotIn("digest", str(preview))
        self.error("not_found", self.action, "west-safe", "view-referral", {"referral": "ref-east-west"})
        self.error("not_found", self.action, "east-house", "view-referral", {"referral": "ref-east-west"})

        # 原站确认可转出，目标站用自己的协调员身份确认可接入。
        confirmed = self.out()
        self.assertEqual(confirmed["state"], "out_confirmed")
        accepted = self.incoming()
        self.assertEqual(accepted["state"], "completed")
        self.assertEqual(accepted["office"], "west-stall")
        self.assertEqual(accepted["ended_permissions"], [])

        # 案件归目标片区，旧片区协调员失去当前办件访问权。
        moved = self.state()
        self.assertEqual(moved["office"], "west-stall")
        self.error("not_found", self.state, "east-coord")
        west_view = self.state("west-coord")
        self.assertTrue(all("digest" not in str(item) for item in west_view["items"]))
        self.assertEqual(self.action("east-coord", "coordinator-queue", {})["items"], [])
        self.assertEqual(
            self.action("west-coord", "list-cases", {})["items"][0]["case"], self.case,
        )

        # 已结束的核验按来源和类别保留为历史（west 无地点岗位，site 结论只能沿用历史）。
        history = self.action("west-coord", "list-findings", {"case": self.case})["items"]
        self.assertEqual({item["category"] for item in history}, {"household", "safety", "site"})
        self.assertTrue(all("reason" not in item for item in history))
        full = self.findings()
        self.assertEqual(set(full), {"household", "safety", "site"})

        # 目标片区经办人须按本片区岗位和居民重新同意取得新权限，不能再授权给东片岗位。
        self.error("forbidden", self.action, "resident-rina", "grant-review", {
            "case": self.case, "version": self.state()["version"], "category": "household",
            "reviewer": "east-house", "permission": "permit-cross", "expires": self.clock() + 3600,
        })

        # 未引用确认的历史结论不能支撑签章，等待清单显示待确认。
        self.error("material_unverified", self.action, "west-coord", "issue-certificate", {
            "case": self.case, "version": self.state()["version"], "certificate": "west-cert-blocked",
        })
        queue = self.action("west-coord", "coordinator-queue", {"status": "awaiting_recognition"})
        self.assertEqual(len(queue["items"]), 1)

        seq = self.findings()
        for category in ("household", "safety", "site"):
            cited = self.action("resident-rina", "cite-finding", {
                "case": self.case, "finding": seq[category], "referral": "ref-east-west",
            })
            self.assertEqual(cited["category"], category)
            self.assertIsNone(cited["recognized"])
            self.error("finding_already_cited", self.action, "resident-rina", "cite-finding", {
                "case": self.case, "finding": seq[category], "referral": "ref-east-west",
            })
        # 居民已引用但协调员尚未确认，仍不能出证。
        self.error("material_unverified", self.action, "west-coord", "issue-certificate", {
            "case": self.case, "version": self.state()["version"], "certificate": "west-cert-still",
        })
        for category in ("household", "safety", "site"):
            recognized = self.action("west-coord", "recognize-finding", {
                "case": self.case, "finding": seq[category],
            })
            self.assertEqual(recognized["category"], category)
        certificate = self.action("west-coord", "issue-certificate", {
            "case": self.case, "version": self.state()["version"], "certificate": "west-cert",
        })
        self.assertTrue(self.desk.verify(certificate)["valid"])
        self.assertTrue(all(item["basis"] == "adopted" for item in certificate["payload"]["checks"]))
        self.assertTrue(self.desk.inspect()["ok"])

    def test_resident_withdrawals_leave_the_old_area_in_charge(self):
        self.claim()
        self.refer()
        self.out()
        withdrawn = self.action("resident-rina", "withdraw-referral", {"referral": "ref-east-west"})
        self.assertEqual(withdrawn["state"], "withdrawn")
        self.error("referral_final", self.action, "resident-rina", "withdraw-referral",
                   {"referral": "ref-east-west"})
        self.error("referral_not_ready", self.incoming)
        self.assertEqual(self.state()["office"], "east-stall")
        second = self.refer("ref-second")
        self.assertEqual(second["state"], "requested")
        listed = self.action("resident-rina", "list-referrals", {})
        self.assertEqual({item["state"] for item in listed["items"]}, {"withdrawn", "requested"})
        self.assertTrue(self.desk.inspect()["ok"])

    def test_timeout_and_clean_expire_referral_so_old_area_continues(self):
        self.claim()
        self.refer(expires=self.clock() + 100)
        self.out()
        self.clock.advance(100)
        view = self.action("west-coord", "view-referral", {"referral": "ref-east-west"})
        self.assertEqual(view["state"], "expired")
        self.error("referral_expired", self.incoming)
        cleaned = self.desk.clean()
        self.assertEqual(cleaned["expired_referrals"], ["ref-east-west"])
        self.assertEqual(self.desk.clean()["expired_referrals"], [])
        self.assertEqual(self.state()["office"], "east-stall")
        again = self.refer("ref-again", expires=self.clock() + 200)
        self.assertEqual(again["state"], "requested")

    def test_three_party_intent_must_name_same_case_target_and_cycle(self):
        self.claim()
        self.refer()
        self.error("referral_intent_changed", self.out, target_office="east-household")
        self.error("referral_intent_changed", self.out, case="other-application")
        self.error("forbidden", self.action, "west-coord", "confirm-referral-out", {
            "referral": "ref-east-west", "case": self.case, "target_office": "west-stall", "cycle": 1,
        })
        self.out()
        self.error("referral_intent_changed", self.incoming, cycle=2)
        self.error("forbidden", self.action, "east-coord", "confirm-referral-in", {
            "referral": "ref-east-west", "case": self.case, "target_office": "west-stall", "cycle": 1,
        })

    def test_target_cannot_accept_before_source_confirmation_or_for_same_area(self):
        self.claim()
        self.error("same_area_referral", self.action, "resident-rina", "request-referral", {
            "case": self.case, "target_office": "east-household", "referral": "bad-area",
            "expires": self.clock() + 3600,
        })
        self.refer()
        self.error("referral_not_ready", self.incoming)
        self.error("referral_open", self.refer, "ref-parallel")

    def test_transfer_ends_unused_authority_and_blocks_source_coordinator_signature(self):
        self.claim()
        doc = digest("待核验住户材料")
        self.action("resident-rina", "attach-material", {
            "case": self.case, "version": self.state()["version"], "category": "household", "digest": doc,
        })
        opened = self.action("resident-rina", "grant-review", {
            "case": self.case, "version": self.state()["version"], "category": "household",
            "reviewer": "east-house", "permission": "permit-live", "expires": self.clock() + 7200,
        })
        self.action("east-house", "open-review", {"permission": "permit-live"})
        self.refer()
        self.out()
        accepted = self.incoming()
        self.assertEqual(accepted["ended_permissions"], ["permit-live"])
        self.error("permission_unavailable", self.action, "east-house", "open-review",
                   {"permission": "permit-live"})
        permits = self.action("resident-rina", "list-permissions", {"case": self.case})["items"]
        self.assertEqual(permits[0]["state"], "withdrawn")
        self.assertEqual(permits[0]["reason"], "referral_transferred")
        # 原协调员不能再出具当前签章（岗位与案件归属片区不符，且已无办件入口）。
        self.error("forbidden", self.action, "east-coord", "issue-certificate", {
            "case": self.case, "version": self.state()["version"], "certificate": "late-east-cert",
        })

    def test_certificate_race_has_a_single_legal_winner(self):
        self.claim()
        self.complete("household", "east-house", digest("住户"), "permit-h")
        self.complete("safety", "east-safe", digest("安全"), "permit-s")
        self.complete("site", "east-site", digest("地点"), "permit-t")
        self.refer("ref-race")
        self.out("ref-race")
        gate = Barrier(2)

        def run(job):
            gate.wait(timeout=3)
            try:
                return job()
            except Refusal as exc:
                return exc.code

        def accept():
            return self.incoming("ref-race")

        def certify():
            return self.action("east-coord", "issue-certificate", {
                "case": self.case, "version": self.state("resident-rina")["version"],
                "certificate": "race-cert",
            })

        with ThreadPoolExecutor(2) as threads:
            answers = list(threads.map(run, (accept, certify)))
        self.assertEqual(sum(isinstance(item, dict) for item in answers), 1)
        self.assertEqual(sum(isinstance(item, str) for item in answers), 1)
        if isinstance(answers[0], dict):
            # 转介先合法办理：目标站接管，原站出证因岗位与归属片区不符而失败。
            self.assertEqual(answers[0]["state"], "completed")
            self.assertEqual(self.state()["office"], "west-stall")
            self.assertEqual(answers[1], "forbidden")
        else:
            # 签章先合法办理：案件进入 certified，接收因状态锁定而失败。
            self.assertEqual(answers[0], "case_locked")
            self.assertTrue(self.desk.verify(answers[1])["valid"])
            self.assertEqual(self.state()["office"], "east-stall")
        self.assertTrue(self.desk.inspect()["ok"])

    def test_certificate_issued_before_transfer_stays_verifiable_and_blocks_referral(self):
        self.claim()
        self.complete("household", "east-house", digest("cert 住户"), "permit-ch")
        self.complete("safety", "east-safe", digest("cert 安全"), "permit-cs")
        self.complete("site", "east-site", digest("cert 地点"), "permit-ct")
        issued = self.action("east-coord", "issue-certificate", {
            "case": self.case, "version": self.state()["version"], "certificate": "east-cert",
        })
        self.assertEqual(self.state()["state"], "certified")
        # 已入证的申请不在 collecting，不能再发起或接收转介。
        self.error("case_locked", self.refer, "ref-locked")
        # 此前依法出具的凭据照旧查证，状态随案件保持 current。
        self.assertEqual(self.desk.verify(issued)["status"], "current")
        self.assertEqual(
            self.action("resident-rina", "view-certificate", {"certificate": "east-cert"})["status"],
            "current",
        )
        # 开始新一轮补正后，原凭据转历史，转介可在新一轮发起。
        self.action("resident-rina", "reopen-case",
                    {"case": self.case, "version": self.state()["version"]})
        self.assertEqual(self.desk.verify(issued)["status"], "historical")
        requested = self.refer("ref-next-cycle")
        self.assertEqual(requested["cycle"], 2)
        self.out("ref-next-cycle", cycle=2)
        accepted = self.incoming("ref-next-cycle", cycle=2)
        self.assertEqual(accepted["state"], "completed")
        # 原协调员此后不能再出具当前签章，旧凭据仍可查证。
        self.assertEqual(self.desk.verify(issued)["status"], "historical")
        self.error("forbidden", self.action, "east-coord", "issue-certificate", {
            "case": self.case, "version": self.state()["version"], "certificate": "east-again",
        })

    def test_redacted_preview_never_exposes_digest_even_after_disclosure(self):
        self.claim()
        doc = digest("受控安全材料摘要")
        self.action("resident-rina", "attach-material", {
            "case": self.case, "version": self.state()["version"], "category": "safety", "digest": doc,
        })
        self.action("resident-rina", "grant-review", {
            "case": self.case, "version": self.state()["version"], "category": "safety",
            "reviewer": "east-safe", "permission": "permit-secret", "expires": self.clock() + 7200,
        })
        self.action("east-safe", "open-review", {"permission": "permit-secret"})
        self.refer()
        preview = self.action("west-coord", "view-referral", {"referral": "ref-east-west"})
        self.assertNotIn(doc, str(preview))
        self.assertNotIn("digest", str(preview).lower())
        self.out()
        before = self.action("west-coord", "view-referral", {"referral": "ref-east-west"})
        self.assertNotIn(doc, str(before))

    def test_cite_requires_completed_referral_and_matching_source_area(self):
        self.claim()
        self.complete("household", "east-house", digest("住户结论"), "permit-cite")
        self.refer()
        seq = self.findings()["household"]
        self.error("referral_not_adoptable", self.action, "resident-rina", "cite-finding", {
            "case": self.case, "finding": seq, "referral": "ref-east-west",
        })
        self.out()
        self.incoming()
        cited = self.action("resident-rina", "cite-finding", {
            "case": self.case, "finding": seq, "referral": "ref-east-west",
        })
        self.assertIsNone(cited["recognized"])
        self.error("forbidden", self.action, "west-safe", "recognize-finding", {
            "case": self.case, "finding": seq,
        })
        recognized = self.action("west-coord", "recognize-finding", {"case": self.case, "finding": seq})
        self.assertIsNotNone(recognized["recognized"])
        self.error("finding_already_recognized", self.action, "west-coord", "recognize-finding",
                   {"case": self.case, "finding": seq})
    def test_auditor_visibility_follows_office_audience_and_immutable_chain(self):
        self.claim()
        self.refer()
        self.out()
        self.incoming()
        east_events = self.action("east-audit", "view-audit", {"limit": 100})["items"]
        west_events = self.action("west-audit", "view-audit", {"limit": 100})["items"]
        east_actions = {event["action"] for event in east_events}
        west_actions = {event["action"] for event in west_events}
        self.assertIn("referral_out_confirmed", east_actions)
        self.assertIn("referral_completed", west_actions)
        self.assertNotIn("referral_requested", west_actions)
        report = self.desk.inspect()
        self.assertTrue(report["ok"])
        self.assertEqual(report["counts"]["referrals"], 1)
        self.assertEqual(report["counts"]["finding_adoptions"], 0)

    def test_idempotent_request_replays_same_result(self):
        self.claim()
        body = {"case": self.case, "target_office": "west-stall", "referral": "ref-idem",
                "expires": self.clock() + 3600}
        first = self.action("resident-rina", "request-referral", body, "fixed-referral-request")
        second = self.action("resident-rina", "request-referral", body, "fixed-referral-request")
        self.assertEqual(first, second)
        changed = dict(body)
        changed["expires"] = self.clock() + 10
        self.error("request_reused", self.action, "resident-rina", "request-referral",
                   changed, "fixed-referral-request")

    def test_referral_index_filters_state_and_hides_pre_accept_digests(self):
        self.claim()
        self.complete("safety", "east-safe", digest("待转安全材料"), "permit-index-secret")
        self.refer()
        resident_list = self.action("resident-rina", "list-referrals", {"state": "requested"})
        self.assertEqual([item["referral"] for item in resident_list["items"]], ["ref-east-west"])
        west_list = self.action("west-coord", "list-referrals", {"state": "requested"})
        self.assertEqual(len(west_list["items"]), 1)
        entry = west_list["items"][0]
        self.assertEqual(entry["pending_items"], [
            {"category": "household", "status": "missing"},
            {"category": "site", "status": "missing"},
        ])
        self.assertNotIn("digest", str(west_list).lower())
        self.assertEqual(
            self.action("west-coord", "list-referrals", {"state": "completed"})["items"], [],
        )
        self.out()
        self.action("resident-rina", "withdraw-referral", {"referral": "ref-east-west"})
        self.assertEqual(
            self.action("east-coord", "list-referrals", {"state": "withdrawn"})["items"][0]["state"],
            "withdrawn",
        )
        self.assertEqual(
            self.action("east-coord", "list-referrals", {"state": "requested"})["items"], [],
        )
