"""轮换策略领域服务：在原有确认流程上补齐可交给签名请求办理的轮换交割状态。

交割生命周期（C1 -> C2）：

    草稿 ──准备核验──> 预备 ──轮换确认──> 交割确认（全量交割生效）
                            └──暂缓回包──> 待补交接 ──补交接──> 交割确认
    草稿/待确认/预备/待补交接 ──撤回记录──> 已撤回

关键约束：
- 未完成准备核验（尚未到「预备」）的轮换不能执行轮换确认。
- 「轮换确认」幂等：同一次轮换重复提交只生效一次全量交割，不会产生第二条有效交割。
- 已生效的「交割确认」不可被撤回、也不可退回「待补交接」——试用组取消无法撤销全量交割。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store

# 新证书已完成准备核验后所处的状态。
PREPARED_STATUSES = ("预备", "待补交接", "交割确认")
EFFECTIVE_STATUS = "交割确认"
WITHDRAWN_STATUS = "已撤回"


class RotateService(BaseModuleService):
    MODULE = "rotate"
    ENTITY = "轮换"
    OPERATION_TERM = "轮换确认"
    LIST_FIELDS = [
        "轮换编号", "旧证书号", "新证书号", "切换时间",
        "准备核验", "交割受理回执", "回包状态", "试用组", "试用名额", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["轮换编号", "旧证书号", "新证书号"]
    STATUS_ORDER = ["草稿", "待确认", "预备", "待补交接", "交割确认", "已撤回"]
    ACTION_RULES = {
        "准备核验": "预备",
        "轮换确认": "交割确认",
        "转入待补交接": "待补交接",
        "补交接": "交割确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]
    # 交割确认要同时落地交接待办，并与签名请求一起提交。
    RELATED_MODULES = ("request", "handover", "certificate")

    # 业务口语里的各种叫法统一到规范动作。
    _ACTION_ALIASES = {
        "准备": "准备核验",
        "预备": "准备核验",
        "完成准备": "准备核验",
        "准备完成": "准备核验",
        "核验准备": "准备核验",
        "暂缓回包": "转入待补交接",
        "暂停回包": "转入待补交接",
        "暂停交割确认回包": "转入待补交接",
        "待补": "转入待补交接",
        "待补交接": "转入待补交接",
        "补充交接": "补交接",
        "回执到达": "补交接",
        "回包到达": "补交接",
        "完成交接": "补交接",
        "确认轮换": "轮换确认",
        "全量确认": "轮换确认",
        "全量启用": "轮换确认",
        "全量交割": "轮换确认",
        "交割确认": "轮换确认",
        "撤回": "撤回记录",
        "撤回轮换": "撤回记录",
    }

    # ------------------------------------------------------------------ 创建

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is None:
            return None, missing
        if not entry.get("试用名额"):
            entry["试用名额"] = "1"
        if not entry.get("准备核验"):
            entry["准备核验"] = "未核验"
        return entry, []

    # ------------------------------------------------------------------ 动作

    def _run_action(self, entry_id: int, action: str, remark: str | None = None) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        action = self._ACTION_ALIASES.get((action or "").strip(), (action or "").strip())

        if action == "准备核验":
            return self._prepare(entry)
        if action == "轮换确认":
            return self._confirm(entry)
        if action == "转入待补交接":
            return self._to_pending_supplement(entry)
        if action == "补交接":
            return self._supplement(entry, remark)
        if action == "撤回记录":
            return self._withdraw(entry)
        if action == "提交确认":
            if entry.get("status") in (EFFECTIVE_STATUS, WITHDRAWN_STATUS):
                return None, f"{self.ENTITY}已处于「{entry['status']}」，不能再提交确认"
            self._set_status(entry, "待确认")
            return entry, f"{self.ENTITY}已提交确认"
        return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

    def _prepare(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        status = entry.get("status")
        if status in (EFFECTIVE_STATUS, WITHDRAWN_STATUS):
            return None, f"{self.ENTITY}已「{status}」，不能再执行准备核验"
        entry["准备核验"] = "已通过"
        entry["回包状态"] = entry.get("回包状态") or "正常"
        self._set_status(entry, "预备")
        return entry, f"{self.ENTITY}已通过准备核验，进入预备"

    def _confirm(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        status = entry.get("status")
        if status == WITHDRAWN_STATUS:
            return None, f"{self.ENTITY}已撤回，不能执行轮换确认"
        if status == EFFECTIVE_STATUS:
            # 幂等：重复提交同一次轮换确认不再产生新的全量交割。
            self._sync_rotation_handover(entry)
            return entry, f"{self.ENTITY}的全量交割已生效，本次重复确认不再重复交割"
        if status not in PREPARED_STATUSES:
            return None, f"{self.ENTITY}尚未通过准备核验，不能执行轮换确认"

        if self._callback_paused(entry):
            self._set_status(entry, "待补交接")
            entry["附注"] = self._append_note(entry.get("附注"), "交割确认回包暂停，待补交接")
            return entry, f"{self.ENTITY}交割确认回包暂停，转入待补交接"

        self._set_status(entry, EFFECTIVE_STATUS)
        self._sync_rotation_handover(entry)
        return entry, f"{self.ENTITY}轮换确认已生效，全量交割完成"

    def _to_pending_supplement(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        status = entry.get("status")
        if status == EFFECTIVE_STATUS:
            return None, "全量交割已生效，不能退回待补交接"
        if status == WITHDRAWN_STATUS:
            return None, f"{self.ENTITY}已撤回，不能转入待补交接"
        if status not in PREPARED_STATUSES:
            return None, f"{self.ENTITY}尚未通过准备核验，不能进入交接"
        entry["回包状态"] = "暂停"
        self._set_status(entry, "待补交接")
        entry["附注"] = self._append_note(entry.get("附注"), "交割确认回包暂停，待补交接")
        return entry, f"{self.ENTITY}已转入待补交接"

    def _supplement(self, entry: dict[str, Any], receipt: str | None = None) -> tuple[dict[str, Any] | None, str]:
        status = entry.get("status")
        if status == EFFECTIVE_STATUS:
            self._sync_rotation_handover(entry)
            return entry, f"{self.ENTITY}的全量交割已生效，无需重复补交接"
        if status != "待补交接":
            return None, f"{self.ENTITY}当前为「{status}」，不在待补交接状态"
        if receipt:
            entry["交割受理回执"] = receipt.strip()
        if not str(entry.get("交割受理回执") or "").strip():
            return None, "缺少交割受理回执，不能完成补交接；可随动作提交回执号"
        entry["回包状态"] = "已回包"
        self._set_status(entry, EFFECTIVE_STATUS)
        self._sync_rotation_handover(entry)
        return entry, f"{self.ENTITY}已补齐交割回执，全量交割生效"

    def _withdraw(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        if entry.get("status") == EFFECTIVE_STATUS:
            return None, "全量交割已生效，不能撤回；试用组取消也不能撤销全量交割"
        self._set_status(entry, WITHDRAWN_STATUS, abnormal=True)
        return entry, f"{self.ENTITY}已撤回"

    # ------------------------------------------------------------- 内部工具

    @staticmethod
    def _set_status(entry: dict[str, Any], status: str, *, abnormal: bool = False) -> None:
        entry["status"] = status
        entry["pending"] = status in ("草稿", "待确认", "预备", "待补交接")
        entry["abnormal"] = abnormal

    @staticmethod
    def _append_note(note: str | None, extra: str) -> str:
        note = str(note or "").strip()
        if not note or note.startswith("轮换策略样例"):
            return extra
        return f"{note}；{extra}" if extra not in note else note

    @staticmethod
    def _callback_paused(entry: dict[str, Any]) -> bool:
        state = str(entry.get("回包状态") or "").strip()
        return bool(state) and any(word in state for word in ("暂停", "待回包", "未回包", "挂起"))

    def _sync_rotation_handover(self, entry: dict[str, Any]) -> None:
        """把生效的全量交割同步到交接待办；同一次轮换只保留一条有效记录。"""
        rotation_no = str(entry.get("轮换编号") or "").strip()
        if not rotation_no:
            return
        rows = store.rows("handover")
        key = f"ROT:{rotation_no}"
        row = next((item for item in rows if item.get("原申请号") == key), None)
        if row is None:
            row = {
                "id": max((int(item.get("id", 0)) for item in rows), default=0) + 1,
                "交接编号": f"HD-{rotation_no}",
                "原申请号": key,
                "轮换编号": rotation_no,
                "负责人": entry.get("负责人"),
                "附注": "",
            }
            rows.append(row)
        row.update({
            "轮换编号": rotation_no,
            "资格类型": "全量已确认资格",
            "试用名额": "不适用",
            "处理结果": "全量交割生效",
            "status": "全量已交割",
            "pending": False,
            "abnormal": False,
        })
        row["附注"] = f"新证书号 {entry.get('新证书号', '')} 全量交割生效，重复确认不重复交割"

    # ------------------------------------------------------------- 回查接口

    def prepared_rotations(self, certificate_no: str) -> list[dict[str, Any]]:
        """返回使用某本证书且已完成准备核验的轮换，供签名请求判断 C2 能否进入签名。"""
        return [
            row for row in store.rows(self.MODULE)
            if certificate_no in (row.get("新证书号"), row.get("旧证书号"))
            and row.get("status") in PREPARED_STATUSES
        ]

    def effective_handovers(self, certificate_no: str) -> list[dict[str, Any]]:
        """切换完成后回查某本证书的有效交割；同一证书只应有一条有效 C2 交割。"""
        rotation_nos = {
            row.get("轮换编号")
            for row in store.rows(self.MODULE)
            if row.get("新证书号") == certificate_no
        }
        return [
            row for row in store.rows("handover")
            if row.get("轮换编号") in rotation_nos
            and row.get("status") == "全量已交割"
            and row.get("资格类型") == "全量已确认资格"
        ]

    def history_for_certificate(self, certificate_no: str) -> list[dict[str, Any]]:
        """回查使用旧证书的历史签名请求，切换不改变这些历史记录。"""
        return [
            row for row in store.rows("request")
            if row.get("签名类型") == certificate_no
        ]
