"""签名请求领域服务：凭轮换交割受理回执受理 C2 试用单，并核对能否转入全量办理。

流转约定：
- C2 未通过准备核验（轮换尚未进入「预备」及之后状态）时，任何签名都不成立：
  试用单只能停在「待准备」，普通新用户的登记直接拒绝。
- 试用单凭「交割受理回执」受理；受理时若轮换已经「交割确认」，则作为
  「全量已确认资格」直接转入全量办理，否则只发「试用资格」并占用一个试用名额。
- 试用组取消只释放试用名额，不触碰轮换状态，更不能撤回已生效的全量交割。
  已按全量资格受理的请求不会被取消改写。
- 同一原申请号在交接待办只保留一行，取消重复报送也只释放一次名额。
"""
from __future__ import annotations

import re
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

PREPARED_STATUSES = ("预备", "待补交接", "交割确认")
EFFECTIVE_STATUS = "交割确认"
TRIAL = "试用资格"
FULL = "全量已确认资格"


class RequestService(BaseModuleService):
    MODULE = "request"
    ENTITY = "签名请求"
    OPERATION_TERM = "交割受理"
    LIST_FIELDS = [
        "请求编号", "请求摘要", "请求时间", "签名类型",
        "关联轮换", "交割受理回执", "申请资格", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["请求编号", "请求摘要", "请求时间"]
    STATUS_ORDER = ["草稿", "待确认", "待准备", "已确认", "已撤回"]
    ACTION_RULES = {
        "交割受理": "已确认",
        "试用受理": "已确认",
        "取消": "已撤回",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["取消", "撤回记录"]
    RELATED_MODULES = ("rotate", "handover", "limit", "revoke")

    _ACTION_ALIASES = {
        "受理": "交割受理",
        "交割接收": "交割受理",
        "凭回执受理": "交割受理",
        "试用组受理": "试用受理",
        "取消通知": "取消",
        "试用组取消": "取消",
        "取消试用": "取消",
        "撤销": "撤回记录",
    }

    def __init__(self) -> None:
        self._create_rejection: str | None = None

    # ------------------------------------------------------------ 登记校验

    def create_message(self, missing: list[str]) -> str:
        if self._create_rejection:
            return self._create_rejection
        return f"缺少必填字段：{'、'.join(missing)}"

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        self._create_rejection = None
        entry, missing = super()._create_entry(values)
        if entry is not None and self._create_rejection:
            rows = store.rows(self.MODULE)
            rows[:] = [row for row in rows if row.get("id") != entry.get("id")]
            return None, [self._create_rejection]
        return entry, missing

    def after_create(self, entry: dict[str, Any]) -> None:
        certificate = str(entry.get("签名类型") or "").strip()
        rotation = self._rotation_for_certificate(certificate)
        qualification = str(entry.get("申请资格") or "").strip()

        if rotation is not None:
            state = self._certificate_state(rotation)
            if qualification == "试用":
                if not self._trial_group_approved(rotation):
                    self._create_rejection = (
                        f"{certificate} 的试用组尚未批准，不能登记试用单"
                    )
                    return
                # 试用单在受理前一律停在待准备；受理时再按轮换状态定试用/全量。
                entry["status"] = "待准备"
                entry["pending"] = True
                if state == "unprepared":
                    entry["附注"] = self._note(entry.get("附注"), "C2 尚未通过准备核验，试用单只能待准备")
                else:
                    entry["附注"] = self._note(entry.get("附注"), "试用单待凭交割受理回执受理")
                return
            elif state != "effective":
                # 普通新用户：全量交割生效前不得使用 C2。
                self._create_rejection = (
                    f"{certificate} 尚未全量交割生效，普通新用户不能使用"
                )
                return

        # 只有真正进入签名的请求才占用额度、承受吊销拦截。
        self._apply_quota_and_revoke(entry)

    @staticmethod
    def _apply_quota_and_revoke(entry: dict[str, Any]) -> None:
        certificate = entry.get("签名类型", "")
        for row in store.rows("revoke"):
            if row.get("证书编号") == certificate:
                entry["abnormal"] = True
                entry["附注"] = "证书已吊销"
                return
        for row in store.rows("limit"):
            try:
                remaining = int(row.get("日剩余量", "0"))
            except (TypeError, ValueError):
                continue
            if remaining <= 0:
                entry["abnormal"] = True
                entry["附注"] = "日配额用完"
                return
            row["日剩余量"] = str(remaining - 1)
            return

    # ------------------------------------------------------------ 动作分派

    def _run_action(self, entry_id: int, action: str, remark: str | None = None) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        action = self._ACTION_ALIASES.get((action or "").strip(), (action or "").strip())

        if action in ("交割受理", "试用受理"):
            return self._accept(entry, force_trial=action == "试用受理", receipt=remark)
        if action == "取消":
            return self._cancel(entry)
        if action == "提交确认":
            if entry.get("status") in ("已确认", "已撤回"):
                return None, f"{self.ENTITY}当前为「{entry.get('status')}」，不能重新提交确认"
            self._set_status(entry, "待确认")
            return entry, f"{self.ENTITY}已提交确认"
        if action == "撤回记录":
            if entry.get("status") == "已确认" and self._has_full_qualification(entry):
                return None, "已按全量资格受理的请求不能撤回，全量交割不受试用组取消影响"
            self._set_status(entry, "已撤回", abnormal=True)
            return entry, f"{self.ENTITY}已撤回"
        return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

    # ------------------------------------------------------------ 交割受理

    def _accept(self, entry: dict[str, Any], *, force_trial: bool,
                receipt: str | None = None) -> tuple[dict[str, Any] | None, str]:
        certificate = str(entry.get("签名类型") or "").strip()
        rotation = self._rotation_for_entry(entry)
        if rotation is None:
            return None, "未找到对应的 C2 轮换，不能凭回执受理"
        if receipt:
            entry["交割受理回执"] = receipt.strip()
        if not str(entry.get("交割受理回执") or "").strip():
            return None, "缺少交割受理回执，不能受理"

        state = self._certificate_state(rotation)
        if state == "unprepared":
            self._set_status(entry, "待准备")
            entry["附注"] = self._note(entry.get("附注"), "C2 未通过准备核验，不能进入任何签名，试用单只能待准备")
            return entry, "C2 未通过准备核验，试用单只能待准备"

        requested = "试用" if force_trial else str(entry.get("申请资格") or "").strip()
        if requested == "试用":
            if not self._trial_group_approved(rotation):
                return None, f"{certificate} 的试用组尚未批准，不能受理试用单"
            if state == "effective":
                # 回包迟到但全量交割已先行生效：核对后转入全量办理，不再占试用名额。
                qualification = FULL
                slot, result = "不适用", "凭交割受理回执核对全量已生效，转入全量办理"
            else:
                if self._used_trial_slots(rotation) >= self._trial_capacity(rotation):
                    return None, "试用名额已用完，不能受理新的试用单"
                qualification = TRIAL
                slot = f"占用试用名额{self._used_trial_slots(rotation) + 1}"
                result = "试用资格独立受理，可继续等待全量交割"
        else:
            if state != "effective":
                entry["附注"] = self._note(entry.get("附注"), "C2 全量交割尚未生效，暂不能转入全量办理")
                self._set_status(entry, "待确认")
                return entry, "C2 全量交割尚未生效，暂不能转入全量办理"
            qualification = FULL
            slot, result = "不适用", "凭交割受理回执转入全量办理"

        self._write_handover(
            entry, rotation, qualification=qualification, slot=slot, result=result, status="已受理",
        )
        self._set_status(entry, "已确认")
        entry["申请资格"] = "试用" if qualification == TRIAL else "全量"
        entry["附注"] = f"已按{qualification}受理"
        return entry, f"签名请求已凭回执受理：{qualification}"

    # ------------------------------------------------------------ 试用组取消

    def _cancel(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        row = self._handover_for_entry(entry)
        if row is not None and row.get("status") == "已释放":
            return entry, "本次试用组取消已释放名额，重复取消不再重复释放"
        if row is not None and row.get("资格类型") == FULL:
            # 全量资格先于取消到达：取消只能证明全量已确认，不能撤回交割。
            row["附注"] = self._note(row.get("附注"), "试用组取消不撤销已生效的全量交割")
            return entry, "R2 已领全量已确认资格，试用组取消不撤销全量交割"

        if row is None:
            self._set_status(entry, "已撤回", abnormal=True)
            entry["附注"] = self._note(entry.get("附注"), "取消时未见试用受理记录，未释放试用名额")
            return entry, "取消已登记，但试用未独立受理，未释放试用名额"

        rotation_no = str(row.get("轮换编号") or "").strip()
        row.update({
            "资格类型": TRIAL,
            "试用名额": f"{row.get('试用名额') or '1'}（已释放）",
            "处理结果": "试用组取消释放试用名额1",
            "status": "已释放",
            "pending": False,
            "abnormal": True,
        })
        note = "试用独立受理记录见本行；全量交割按原轮换继续，本次取消不等于全量撤回"
        rotation = self._rotation_by_no(rotation_no)
        if rotation is not None:
            note = (
                f"试用独立受理记录见本行；全量交割继续，轮换状态为「{rotation.get('status')}」，"
                "本次取消不等于全量撤回"
            )
        row["附注"] = self._note(row.get("附注"), note)
        self._set_status(entry, "已撤回", abnormal=True)
        entry["附注"] = self._note(entry.get("附注"), "试用组取消，释放试用名额 1 个")
        return entry, "试用组取消：R2 试用资格已取消，释放试用名额1个；全量交割不受影响"

    # ------------------------------------------------------------ 待办同步

    def _write_handover(
        self,
        entry: dict[str, Any],
        rotation: dict[str, Any],
        *,
        qualification: str,
        slot: str,
        result: str,
        status: str,
    ) -> None:
        rows = store.rows("handover")
        request_no = str(entry.get("请求编号") or "").strip()
        key = f"REQ:{request_no}"
        row = next((item for item in rows if item.get("原申请号") == key), None)
        if row is None:
            row = {
                "id": max((int(item.get("id", 0)) for item in rows), default=0) + 1,
                "交接编号": f"HD-{request_no}",
                "原申请号": key,
                "负责人": entry.get("负责人"),
                "附注": "",
            }
            rows.append(row)
        row.update({
            "原申请号": key,
            "轮换编号": str(rotation.get("轮换编号") or ""),
            "资格类型": qualification,
            "试用名额": slot,
            "受理回执": str(entry.get("交割受理回执") or ""),
            "处理结果": result,
            "status": status,
            "pending": False,
            "abnormal": False,
        })

    # ------------------------------------------------------------ 回查工具

    def _rotation_for_entry(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        rotation_no = str(entry.get("关联轮换") or "").strip()
        if rotation_no:
            rotation = self._rotation_by_no(rotation_no)
            if rotation is not None:
                return rotation
        return self._rotation_for_certificate(str(entry.get("签名类型") or "").strip())

    @staticmethod
    def _rotation_by_no(rotation_no: str) -> dict[str, Any] | None:
        return next(
            (row for row in store.rows("rotate")
             if str(row.get("轮换编号") or "").strip() == rotation_no),
            None,
        )

    @staticmethod
    def _rotation_for_certificate(certificate: str) -> dict[str, Any] | None:
        """新证书号命中的轮换才是"未生效 C2"这类准入判定的对象；
        旧证书号上的历史请求属于切换前业务，不受 C2 交割状态影响。

        同一本新证书可能对应多条轮换，按生效程度取"最靠后"的一条：
        已交割确认 > 预备/待补交接 > 其余，避免旧草稿把已生效的 C2 挡回去。
        """
        if not certificate:
            return None
        candidates = [
            row for row in store.rows("rotate") if row.get("新证书号") == certificate
        ]
        if not candidates:
            return None
        priority = {"交割确认": 0, "预备": 1, "待补交接": 1, "待确认": 2, "草稿": 3, "已撤回": 4}
        return min(candidates, key=lambda row: priority.get(row.get("status"), 5))

    @staticmethod
    def _certificate_state(rotation: dict[str, Any]) -> str:
        status = rotation.get("status")
        if status == EFFECTIVE_STATUS:
            return "effective"
        if status in PREPARED_STATUSES:
            return "prepared"
        return "unprepared"

    @staticmethod
    def _trial_group_approved(rotation: dict[str, Any]) -> bool:
        value = str(rotation.get("试用组") or "").strip()
        if not value:
            return False
        return not any(word in value for word in ("未批准", "待批准", "未核验", "驳回"))

    @staticmethod
    def _trial_capacity(rotation: dict[str, Any]) -> int:
        text = str(rotation.get("试用名额") or "1")
        match = re.search(r"\d+", text)
        return max(int(match.group()) if match else 1, 1)

    def _used_trial_slots(self, rotation: dict[str, Any]) -> int:
        rotation_no = str(rotation.get("轮换编号") or "")
        return sum(
            1 for row in store.rows("handover")
            if row.get("轮换编号") == rotation_no
            and row.get("资格类型") == TRIAL
            and row.get("status") in ("已受理", "全量已交割")
        )

    @staticmethod
    def _handover_for_entry(entry: dict[str, Any]) -> dict[str, Any] | None:
        request_no = str(entry.get("请求编号") or "").strip()
        return next(
            (row for row in store.rows("handover")
             if row.get("原申请号") == f"REQ:{request_no}"),
            None,
        )

    def _has_full_qualification(self, entry: dict[str, Any]) -> bool:
        row = self._handover_for_entry(entry)
        return bool(row and row.get("资格类型") == FULL)

    @staticmethod
    def _set_status(entry: dict[str, Any], status: str, *, abnormal: bool | None = None) -> None:
        entry["status"] = status
        entry["pending"] = status in ("草稿", "待确认", "待准备")
        if abnormal is not None:
            entry["abnormal"] = abnormal

    @staticmethod
    def _note(note: str | None, extra: str) -> str:
        note = str(note or "").strip()
        if not note or note.startswith("签名请求样例"):
            return extra
        return note if extra in note else f"{note}；{extra}"

    # ------------------------------------------------------------ 对外回查

    def qualification_proof(self, request_no: str) -> dict[str, Any] | None:
        """按原申请号回查该请求实际领到的是试用资格还是全量已确认资格。"""
        row = next(
            (item for item in store.rows("handover")
             if item.get("原申请号") == f"REQ:{request_no}"),
            None,
        )
        if row is None:
            return None
        return {
            "原申请号": row.get("原申请号"),
            "请求编号": request_no,
            "轮换编号": row.get("轮换编号"),
            "资格类型": row.get("资格类型"),
            "试用名额": row.get("试用名额"),
            "状态": row.get("status"),
            "处理结果": row.get("处理结果"),
        }
