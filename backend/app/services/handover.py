"""交接待办领域服务：承接轮换交割与签名请求受理的同步结果。

每一行以「原申请号」为主键（轮换记 ``ROT:<轮换编号>``，请求记 ``REQ:<请求编号>``），
因此按原号可以回查：
- 这条请求领到的是「试用资格」还是「全量已确认资格」；
- 试用组取消应释放的试用名额落在哪一行；
- 同一次轮换确认是否只留下一条有效全量交割。

本模块只作为交割结果的落点与回查台账，实际的资格判定在轮换与签名请求服务里完成；
行由它们在同一事务内写入，避免出现半截待办。
"""
from __future__ import annotations

from app.services.base import BaseModuleService


class HandoverService(BaseModuleService):
    MODULE = "handover"
    ENTITY = "交接待办"
    OPERATION_TERM = "交接确认"
    LIST_FIELDS = [
        "交接编号", "原申请号", "轮换编号", "资格类型",
        "试用名额", "受理回执", "处理结果", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["交接编号", "原申请号"]
    STATUS_ORDER = ["待受理", "已受理", "全量已交割", "已释放", "已撤回"]
    ACTION_RULES = {"交接确认": "已受理", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def create_entry(self, values):
        # 交接待办只应由轮换/请求在同一事务内落账，手工登记容易产生无主行。
        return None, ["交接待办由轮换与签名请求自动同步，不支持手工登记"]

    def create_message(self, missing):
        return "交接待办由轮换与签名请求自动同步，不支持手工登记"
