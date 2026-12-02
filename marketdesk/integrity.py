"""离线对账签章、材料和实际授权事实。"""

import json

from . import audit, certificates, consultations, identity, materials, referrals
from .contracts import CHECKLISTS, HEX


def scan_permits(db):
    for grant in db.execute("SELECT * FROM permissions ORDER BY code"):
        active = grant["state"] in {"viewed", "issued"}
        row = materials.case(db, grant["case_id"])
        found = db.execute("SELECT * FROM findings WHERE permission=?", (grant["code"],)).fetchone()
        if grant["owner"] != row["owner"]:
            yield "permission_subject", grant["code"]
        reviewer = identity.lookup(db, grant["reviewer"])
        if reviewer is not None and identity.office(db, grant["office"], live=False)["area"] != reviewer["area"]:
            yield "permission_area", grant["code"]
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
        if action.get("basis", "local") != "local":
            if action["basis"] != "adopted":
                return False
            adoption = referrals.adoption_row(db, row["case_id"], found["seq"])
            if (adoption is None or adoption["recognized"] is None
                    or adoption["recognized"] > row["issued"]):
                return False
        elif identity.office(db, found["office"], live=False)["area"] != identity.office(
                db, row["office"], live=False)["area"]:
            # 外片区结论未走引用与确认程序，不能直接支撑本片区签章。
            return False
        categories.add(action["category"])
    return categories == CHECKLISTS[body["topic"]]


def scan_referrals(db):
    for row in db.execute("SELECT * FROM referrals ORDER BY code"):
        case_row = materials.case(db, row["case_id"])
        source = identity.office(db, row["source_office"], live=False)
        target = identity.office(db, row["target_office"], live=False)
        if source["area"] == target["area"] or row["owner"] != case_row["owner"]:
            yield "referral_subject", row["code"]
        if row["state"] in referrals.ACTIVE_STATES:
            if case_row["office"] != row["source_office"] or row["cycle"] != case_row["cycle"]:
                yield "referral_active", row["code"]
        elif row["state"] == "completed":
            if case_row["office"] != row["target_office"] or row["completed"] is None:
                yield "referral_completion", row["code"]
            leftover = db.execute(
                """SELECT count(*) AS n FROM permissions p JOIN people e ON e.code=p.reviewer
                   JOIN offices o ON o.code=e.office
                   WHERE p.case_id=? AND p.state IN ('issued','viewed') AND o.area=?""",
                (row["case_id"], identity.office(db, row["source_office"], live=False)["area"]),
            ).fetchone()["n"]
            if leftover:
                yield "referral_permission_ended", row["code"]


def scan_adoptions(db):
    for row in db.execute("SELECT * FROM finding_adoptions ORDER BY finding_seq"):
        finding = db.execute("SELECT * FROM findings WHERE seq=?", (row["finding_seq"],)).fetchone()
        referral = db.execute("SELECT * FROM referrals WHERE code=?", (row["referral"],)).fetchone()
        case_row = materials.case(db, row["case_id"])
        if (finding is None or referral is None or finding["case_id"] != row["case_id"]
                or finding["category"] != row["category"]
                or identity.office(db, finding["office"], live=False)["area"]
                != identity.office(db, row["source_office"], live=False)["area"]):
            yield "adoption_finding", row["finding_seq"]
            continue
        if (referral["state"] != "completed" or referral["code"] != row["referral"]
                or case_row["office"] != referral["target_office"]
                or identity.office(db, row["source_office"], live=False)["area"]
                != identity.office(db, referral["source_office"], live=False)["area"]):
            yield "adoption_referral", row["finding_seq"]
        if row["recognized"] is not None and row["recognized"] < row["resident_consented"]:
            yield "adoption_order", row["finding_seq"]


def inspect(db, key):
    chain = audit.inspect(db)
    physical = db.execute("PRAGMA integrity_check(1)").fetchone()[0] == "ok"
    references = db.execute("PRAGMA foreign_key_check").fetchone() is None
    failures = []
    checks = () if not physical or not references else (
        scan_cases(db, key), scan_card_updates(db), scan_versions(db),
        scan_permits(db), scan_certificates(db, key), scan_referrals(db), scan_adoptions(db),
    )
    for section in checks:
        for check, identifier in section:
            failures.append({"check": check, "record": identifier})
            if len(failures) >= 40:
                break
        if len(failures) >= 40:
            break
    counts = {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in
              ("consultations", "cases", "permissions", "findings", "certificates",
               "referrals", "finding_adoptions")}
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
