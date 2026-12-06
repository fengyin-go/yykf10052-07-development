"""轮换交割场景：C1 -> C2 的预备、交割确认、待补交接与试用/全量资格。"""
import pytest

from app.services import SERVICES


@pytest.fixture()
def rotate():
    return SERVICES["rotate"]


@pytest.fixture()
def req():
    return SERVICES["request"]


def _new_rotation(rotate, *, old="C1", new="C2", trial_group="已批准",
                  quota="2", receipt="RECEIPT-C2") -> dict:
    rotation, missing = rotate.create_entry({
        "轮换编号": "ROTA-T1",
        "旧证书号": old,
        "新证书号": new,
        "切换时间": "2026-12-01",
        "准备核验": "未核验",
        "交割受理回执": receipt,
        "回包状态": "正常",
        "试用组": trial_group,
        "试用名额": quota,
        "负责人": "轮换经办人",
    })
    assert rotation is not None, missing
    return rotation


def _status(rotate, rotation):
    return rotate.get_entry(rotation["id"])["status"]


def _handover_rows():
    return SERVICES["handover"].list_entries(size=200)[0]


def _new_request(req, *, no="R2", cert="C2", rotation_no="ROTA-T1",
                 qualification="试用", receipt="RECEIPT-C2"):
    entry, missing = req.create_entry({
        "请求编号": no,
        "请求摘要": "试用组首笔",
        "请求时间": "2026-12-02",
        "签名类型": cert,
        "关联轮换": rotation_no,
        "交割受理回执": receipt,
        "申请资格": qualification,
        "负责人": "试用组经办人",
    })
    assert entry is not None, missing
    return entry


def _regular_request(req, *, no="R9", cert="C2"):
    return req.create_entry({
        "请求编号": no, "请求摘要": "普通客户", "请求时间": "2026-12-02",
        "签名类型": cert, "申请资格": "正式",
    })


class TestRotationHandover:
    def test_unprepared_rotation_cannot_be_confirmed(self, rotate):
        rotation = _new_rotation(rotate)
        assert _status(rotate, rotation) == "草稿"
        result, message = rotate.run_action(rotation["id"], "轮换确认")
        assert result is None
        assert "准备核验" in message

    def test_prepare_then_confirm_creates_single_effective_handover(self, rotate):
        rotation = _new_rotation(rotate)
        prepared, _ = rotate.run_action(rotation["id"], "准备核验")
        assert prepared["status"] == "预备"

        confirmed, _ = rotate.run_action(rotation["id"], "轮换确认")
        assert confirmed["status"] == "交割确认"

        # 幂等：重复提交同一次轮换确认只生效一次全量交割。
        again, _ = rotate.run_action(rotation["id"], "轮换确认")
        assert again["status"] == "交割确认"
        rotation_rows = [
            row for row in _handover_rows()
            if row.get("原申请号") == "ROT:ROTA-T1" and row["status"] == "全量已交割"
        ]
        assert len(rotation_rows) == 1
        assert rotate.effective_handovers("C2") == rotation_rows

    def test_paused_callback_goes_pending_then_supplements(self, rotate):
        rotation = _new_rotation(rotate, receipt="")
        rotate.run_action(rotation["id"], "准备核验")
        pending, _ = rotate.run_action(rotation["id"], "转入待补交接")
        assert pending["status"] == "待补交接"

        blocked, message = rotate.run_action(rotation["id"], "补交接")
        assert blocked is None
        assert "回执" in message

        done, _ = rotate.run_action(rotation["id"], "补交接", "RECEIPT-C2")
        assert done["status"] == "交割确认"

    def test_effective_handover_cannot_be_withdrawn(self, rotate):
        rotation = _new_rotation(rotate)
        rotate.run_action(rotation["id"], "准备核验")
        rotate.run_action(rotation["id"], "轮换确认")
        result, message = rotate.run_action(rotation["id"], "撤回记录")
        assert result is None
        assert "不能撤回" in message
        assert _status(rotate, rotation) == "交割确认"

    def test_effective_handover_cannot_revert_to_pending(self, rotate):
        rotation = _new_rotation(rotate)
        rotate.run_action(rotation["id"], "准备核验")
        rotate.run_action(rotation["id"], "轮换确认")
        result, _ = rotate.run_action(rotation["id"], "转入待补交接")
        assert result is None
        assert _status(rotate, rotation) == "交割确认"


class TestRequestQualification:
    def test_unverified_c2_trial_only_waits(self, rotate, req):
        _new_rotation(rotate)
        entry = _new_request(req)
        assert entry["status"] == "待准备"

    def test_unverified_c2_blocks_any_signature(self, rotate, req):
        _new_rotation(rotate)
        entry = _new_request(req)
        accepted, message = req.run_action(entry["id"], "交割受理")
        assert accepted["status"] == "待准备"
        assert "未通过准备核验" in message

        regular, missing = _regular_request(req)
        assert regular is None
        assert "普通新用户不能使用" in missing[0]

    def test_trial_can_be_accepted_after_prepare(self, rotate, req):
        rotation = _new_rotation(rotate)
        entry = _new_request(req)
        rotate.run_action(rotation["id"], "准备核验")

        accepted, _ = req.run_action(entry["id"], "交割受理")
        assert accepted["status"] == "已确认"
        assert accepted["申请资格"] == "试用"
        assert req.qualification_proof("R2")["资格类型"] == "试用资格"

    def test_regular_user_needs_effective_handover(self, rotate, req):
        rotation = _new_rotation(rotate)
        rotate.run_action(rotation["id"], "准备核验")
        regular, _ = _regular_request(req)
        assert regular is None

        rotate.run_action(rotation["id"], "轮换确认")
        regular, missing = _regular_request(req)
        assert regular is not None, missing

    def test_late_receipt_upgrades_trial_to_full(self, rotate, req):
        """R2 回包迟到，但经办人先确认了全量启用：凭回执受理时按全量资格落账。"""
        rotation = _new_rotation(rotate)
        rotate.run_action(rotation["id"], "准备核验")
        entry = _new_request(req)
        assert entry["status"] == "待准备"

        rotate.run_action(rotation["id"], "轮换确认")
        accepted, _ = req.run_action(entry["id"], "交割受理")
        assert accepted["status"] == "已确认"
        proof = req.qualification_proof("R2")
        assert proof["资格类型"] == "全量已确认资格"
        assert proof["试用名额"] == "不适用"

    def test_cancel_after_full_does_not_revoke_handover(self, rotate, req):
        rotation = _new_rotation(rotate)
        rotate.run_action(rotation["id"], "准备核验")
        rotate.run_action(rotation["id"], "轮换确认")
        entry = _new_request(req)
        req.run_action(entry["id"], "交割受理")
        assert req.qualification_proof("R2")["资格类型"] == "全量已确认资格"

        # 试用组取消不能撤销已经生效的全量交割
        cancelled, message = req.run_action(entry["id"], "取消")
        assert "不撤销" in message
        assert _status(rotate, rotation) == "交割确认"
        assert any(
            row["status"] == "全量已交割"
            for row in _handover_rows() if row.get("原申请号") == "ROT:ROTA-T1"
        )

    def test_cancel_releases_only_trial_slot(self, rotate, req):
        rotation = _new_rotation(rotate)
        rotate.run_action(rotation["id"], "准备核验")
        entry = _new_request(req)
        req.run_action(entry["id"], "交割受理")
        assert req.qualification_proof("R2")["资格类型"] == "试用资格"

        _, message = req.run_action(entry["id"], "取消")
        assert "释放试用名额1个" in message
        proof = req.qualification_proof("R2")
        assert proof["状态"] == "已释放"
        assert "已释放" in proof["试用名额"]
        # 全量交割仍需继续，轮换状态不受取消影响
        assert _status(rotate, rotation) == "预备"
        assert req.run_action(entry["id"], "取消")[1].startswith("本次试用组取消已释放名额")

    def test_cancel_unknown_trial_does_not_release(self, rotate, req):
        rotation = _new_rotation(rotate)
        rotate.run_action(rotation["id"], "准备核验")
        entry = _new_request(req, no="R7")
        _, message = req.run_action(entry["id"], "取消")
        assert "未释放试用名额" in message
        assert req.qualification_proof("R7") is None

    def test_cancel_while_callback_paused_keeps_full_pending(self, rotate, req):
        """暂停交割确认回包时收到 R2 取消：试用独立受理且释放名额，全量仍需继续。"""
        rotation = _new_rotation(rotate, receipt="", quota="2")
        rotate.run_action(rotation["id"], "准备核验")
        rotate.run_action(rotation["id"], "转入待补交接")
        entry = _new_request(req)
        req.run_action(entry["id"], "交割受理")
        assert req.qualification_proof("R2")["资格类型"] == "试用资格"

        _, message = req.run_action(entry["id"], "取消")
        assert "全量交割不受影响" in message
        assert _status(rotate, rotation) == "待补交接"

        # 回包补齐后全量交割仍可继续生效，且只留一条有效交割
        done, _ = rotate.run_action(rotation["id"], "补交接", "RECEIPT-C2")
        assert done["status"] == "交割确认"
        assert len(rotate.effective_handovers("C2")) == 1

    def test_request_cannot_double_issue_trial_slots(self, rotate, req):
        rotation = _new_rotation(rotate, quota="1")
        rotate.run_action(rotation["id"], "准备核验")
        first = _new_request(req, no="R2")
        req.run_action(first["id"], "交割受理")

        second = _new_request(req, no="R3")
        blocked, message = req.run_action(second["id"], "交割受理")
        assert blocked is None
        assert "试用名额已用完" in message

    def test_history_of_c1_remains_after_switch(self, rotate, req):
        rotation = _new_rotation(rotate, old="C1", new="C2")
        rotate.run_action(rotation["id"], "准备核验")
        rotate.run_action(rotation["id"], "轮换确认")
        assert len(rotate.effective_handovers("C2")) == 1

        legacy, missing = req.create_entry({
            "请求编号": "R0", "请求摘要": "C1 历史", "请求时间": "2026-11-01",
            "签名类型": "C1", "申请资格": "正式",
        })
        assert legacy is not None, missing
        history = rotate.history_for_certificate("C1")
        assert any(row.get("请求编号") == "R0" for row in history)
