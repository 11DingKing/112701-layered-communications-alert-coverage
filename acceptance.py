"""本地告警与规则换版验收服务。

只读取本地合成记录，不接收真实流量。三个独立来源：

``policy``
    规则（按设备 / 按服务确认的口径、受保护的通信业务范围）、区域批准。
``deployment``
    区域批准回执与实际启用时间、已经发出的告警。
``coverage``
    各观察点的告警通知、观察覆盖样本（含未知原因）。

核心约束：

* 规则是否实际启用，以“已核实批准 + 已接受回执 + 实际启用时间”三者为准；
  只有批准或只有排队回执的点，继续按既有规则工作。
* 已经发出的告警保留登记时的规则依据；新版本不替旧记录改名。
* 同一事件可以在县网和市端各留一条，只有存在可信关联时才去重，
  但事件本身只计一次，不会因为观察点多而翻倍。
* 没有观察记录不等于“已确认正常”：未知样本区分设备暂未发出、
  采集缺失和尚待确认三种原因。
* 某个保护区域失去观察能力时，暂缓下一批启用并留下维护线索，
  其它仍有合法记录的业务照常审计。
"""
from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
from typing import Any

from records_view import load_sources

#: 未知观察样本的三种原因。
UNKNOWN_REASONS = {
    "device-not-emitted": "设备暂未发出",
    "collection-missing": "采集缺失",
    "awaiting-confirmation": "尚待确认",
}

#: 覆盖材料没有写业务范围时，按该区域观察业务登记。
DEFAULT_SERVICE = "observations"

#: 市端/联合观察点没有自己的规则适用范围，依据从同事件的县网记录借用。
SHARED_POINTS = {"joint", "city", "市端"}

COVER_RANK = {"unknown": 0, "partial": 1, "full": 2}
APPROVAL_STATES = ("submitted", "confirmed", "rejected")
RULE_UNITS = ("device", "service")
MIGRATION_SCOPE = "migration"
MIN_TIME = -(10**18)


class AcceptanceError(ValueError):
    """登记材料或操作不满足验收服务的要求。"""


# ---------------------------------------------------------------------------
# 字段校验
# ---------------------------------------------------------------------------

def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _text(row: dict, key: str, source: str, *, optional: bool = False) -> str | None:
    value = row.get(key)
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value:
        raise AcceptanceError(f"{source}:{row.get('id', '?')} 的 {key} 需要非空文本")
    return value


def _integer(row: dict, key: str, source: str, *, optional: bool = False) -> int | None:
    value = row.get(key)
    if value is None and optional:
        return None
    if not _is_int(value):
        raise AcceptanceError(f"{source}:{row.get('id', '?')} 的 {key} 需要整数")
    return value


def _boolean(row: dict, key: str, source: str) -> bool | None:
    value = row.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise AcceptanceError(f"{source}:{row.get('id', '?')} 的 {key} 需要布尔值")
    return value


def _list(row: dict, key: str, source: str, *, optional: bool = False) -> list | None:
    value = row.get(key)
    if value is None and optional:
        return None
    if not isinstance(value, list):
        raise AcceptanceError(f"{source}:{row.get('id', '?')} 的 {key} 需要数组")
    return value


def _names(row: dict, key: str, source: str, *, optional: bool = False) -> list[str] | None:
    values = _list(row, key, source, optional=optional)
    if values is None:
        return None
    if not values or any(not isinstance(item, str) or not item for item in values):
        raise AcceptanceError(f"{source}:{row.get('id', '?')} 的 {key} 需要非空名称数组")
    if len(values) != len(set(values)):
        raise AcceptanceError(f"{source}:{row.get('id', '?')} 的 {key} 有重复名称")
    return values


def _interval(row: dict, source: str, *, optional: bool = False) -> tuple[int, int] | None:
    value = row.get("interval")
    if value is None and optional:
        return None
    if not isinstance(value, list) or len(value) != 2 or not all(_is_int(item) for item in value):
        raise AcceptanceError(f"{source}:{row.get('id', '?')} 的 interval 需要两个整数端点")
    if value[0] > value[1]:
        raise AcceptanceError(f"{source}:{row.get('id', '?')} 的 interval 起点晚于终点")
    return value[0], value[1]


def _unknown_reason(row: dict, source: str) -> str | None:
    value = _text(row, "reason", source, optional=True)
    if value is not None and value not in UNKNOWN_REASONS:
        raise AcceptanceError(
            f"{source}:{row.get('id', '?')} 的 reason 需要 {sorted(UNKNOWN_REASONS)} 之一")
    return value


# ---------------------------------------------------------------------------
# 区间工具
# ---------------------------------------------------------------------------

def _clip(interval: tuple[int, int], bounds: tuple[int, int]) -> tuple[int, int] | None:
    start = max(interval[0], bounds[0])
    end = min(interval[1], bounds[1])
    return (start, end) if start <= end else None


def _overlaps(left: tuple[int, int], right: tuple[int, int]) -> bool:
    return left[0] <= right[1] and right[0] <= left[1]


def _arrival(row: dict) -> int:
    return row.get("received", MIN_TIME)


# ---------------------------------------------------------------------------
# 登记材料
# ---------------------------------------------------------------------------

class Registry:
    """三份独立来源的只读索引，外加值班台提交的批准和回执（仅内存）。"""

    def __init__(self, sources: dict[str, list[dict]]):
        for name in ("policy", "coverage", "deployment"):
            if name not in sources:
                raise AcceptanceError(f"缺少来源 {name}")
        self.sources = sources
        self.policies: dict[str, dict] = {}
        self.approvals: list[dict] = []
        self.receipts: list[dict] = []
        self.alerts: list[dict] = []
        self.notices: list[dict] = []
        self.coverage: list[dict] = []
        self._regions: set[str] = set()
        self._index_policies()
        self._index_deployment()
        self._index_coverage()
        for policy in self.policies.values():
            self._regions.update(policy["applies"])

    # -- policy ------------------------------------------------------------
    def _index_policies(self) -> None:
        for row in self.sources["policy"]:
            if "state" in row or "revision" in row:
                self._add_approval(row)
            else:
                self._add_policy(row)
        for approval in self.approvals:
            if approval["revision"] not in self.policies:
                raise AcceptanceError(
                    f"policy:{approval['id']} 指向未登记的规则 {approval['revision']}")

    def _add_policy(self, row: dict) -> None:
        policy_id = _text(row, "id", "policy")
        unit = _text(row, "unit", "policy")
        if unit not in RULE_UNITS:
            raise AcceptanceError(f"policy:{policy_id} 的 unit 需要 device 或 service")
        entry = {"id": policy_id, "unit": unit,
                 "applies": _names(row, "applies", "policy"),
                 "protected": _names(row, "protected", "policy")}
        for key in ("scope", "supersedes"):
            value = _text(row, key, "policy", optional=True)
            if value is not None:
                entry[key] = value
        self.policies[policy_id] = entry
        self._regions.update(entry["applies"])

    def _add_approval(self, row: dict) -> None:
        approval = {"id": _text(row, "id", "policy"),
                    "region": _text(row, "region", "policy"),
                    "revision": _text(row, "revision", "policy"),
                    "state": _text(row, "state", "policy")}
        if approval["state"] not in APPROVAL_STATES:
            raise AcceptanceError(
                f"policy:{approval['id']} 的 state 不在 {APPROVAL_STATES}")
        self.approvals.append(approval)
        self._regions.add(approval["region"])

    # -- deployment --------------------------------------------------------
    def _index_deployment(self) -> None:
        for row in self.sources["deployment"]:
            if "accepted" in row or "effective" in row:
                self._add_receipt(row)
            else:
                self._add_alert(row)
        for alert in self.alerts:
            self._validate_alert(alert)

    def _add_receipt(self, row: dict) -> None:
        receipt_id = _text(row, "id", "deployment")
        revision = _text(row, "revision", "deployment")
        if revision not in self.policies:
            raise AcceptanceError(f"deployment:{receipt_id} 指向未登记的规则 {revision}")
        accepted = _boolean(row, "accepted", "deployment")
        effective = _integer(row, "effective", "deployment", optional=True)
        if accepted is False and effective is not None:
            raise AcceptanceError(f"deployment:{receipt_id} 未接受却有实际启用时间")
        if accepted is None:
            accepted = effective is not None
        region = _text(row, "region", "deployment")
        self.receipts.append({"id": receipt_id, "region": region,
                              "revision": revision, "accepted": accepted,
                              "effective": effective})
        self._regions.add(region)

    def _add_alert(self, row: dict) -> None:
        alert_id = _text(row, "id", "deployment")
        revision = _text(row, "revision", "deployment", optional=True)
        if revision is not None and revision not in self.policies:
            raise AcceptanceError(f"deployment:{alert_id} 引用了未登记的规则 {revision}")
        unit = row.get("unit")
        if unit is not None and unit not in RULE_UNITS:
            raise AcceptanceError(f"deployment:{alert_id} 的 unit 需要 device 或 service")
        alert = {"kind": "alert", "id": alert_id,
                 "region": _text(row, "region", "deployment"),
                 "revision": revision,
                 "event": _text(row, "event", "deployment", optional=True),
                 "service": _text(row, "scope", "deployment", optional=True),
                 "device": _text(row, "detected", "deployment", optional=True),
                 "interval": _interval(row, "deployment", optional=True),
                 "recorded": _integer(row, "recorded", "deployment", optional=True),
                 "point": _text(row, "point", "deployment", optional=True),
                 "unit": unit}
        if unit is not None and revision is not None and unit != self.policies[revision]["unit"]:
            raise AcceptanceError(
                f"deployment:{alert_id} 的确认口径与规则 {revision} 不一致")
        self.alerts.append(alert)
        self._regions.add(alert["region"])

    def _validate_alert(self, alert: dict) -> None:
        if alert["revision"] is None:
            return
        policy = self.policies[alert["revision"]]
        if alert["region"] in SHARED_POINTS:
            # 市端/联合观察点不在规则的区域适用范围里，只承载副本。
            pass
        elif alert["region"] not in policy["applies"]:
            raise AcceptanceError(
                f"deployment:{alert['id']} 的区域不在规则 {alert['revision']} 的适用范围")
        if alert["service"] is not None and alert["service"] not in policy["protected"]:
            raise AcceptanceError(
                f"deployment:{alert['id']} 的业务范围不在规则 "
                f"{alert['revision']} 的保护范围")

    # -- coverage ----------------------------------------------------------
    def _index_coverage(self) -> None:
        for row in self.sources["coverage"]:
            if "cover" in row:
                self._add_observation(row)
            else:
                self._add_notice(row)

    def _add_observation(self, row: dict) -> None:
        observation_id = _text(row, "id", "coverage")
        state = _text(row, "cover", "coverage")
        if state not in COVER_RANK:
            raise AcceptanceError(
                f"coverage:{observation_id} 的 cover 不在 {sorted(COVER_RANK)}")
        reason = _unknown_reason(row, "coverage")
        if state == "unknown" and reason is None:
            # 没有注明原因时不能替登记方推断，按尚待确认登记，绝不当作正常。
            reason = "awaiting-confirmation"
        region = _text(row, "region", "coverage")
        self.coverage.append({
            "kind": "observation", "id": observation_id, "region": region,
            "service": _text(row, "service", "coverage", optional=True) or DEFAULT_SERVICE,
            "interval": _interval(row, "coverage"), "cover": state,
            "reason": reason,
            "received": _integer(row, "received", "coverage", optional=True),
            "point": _text(row, "point", "coverage", optional=True)})
        self._regions.add(region)

    def _add_notice(self, row: dict) -> None:
        notice_id = _text(row, "id", "coverage")
        action = _text(row, "action", "coverage", optional=True)
        if action is not None and action not in ("confirm", "unknown"):
            raise AcceptanceError(
                f"coverage:{notice_id} 的 action 需要 confirm 或 unknown")
        reason = _unknown_reason(row, "coverage")
        if action == "unknown" and reason is None:
            reason = "awaiting-confirmation"
        revision = _text(row, "revision", "coverage", optional=True)
        if revision is not None and revision not in self.policies:
            raise AcceptanceError(
                f"coverage:{notice_id} 引用了未登记的规则 {revision}")
        event = _text(row, "event", "coverage", optional=True)
        if event is None and action is None:
            raise AcceptanceError(f"coverage:{notice_id} 需要 event 或 action")
        region = _text(row, "region", "coverage")
        self.notices.append({
            "kind": "notice", "id": notice_id, "region": region,
            "event": event,
            "service": _text(row, "service", "coverage", optional=True),
            "scope": _text(row, "scope", "coverage", optional=True),
            "revision": revision,
            "device": _text(row, "device", "coverage", optional=True),
            "interval": _interval(row, "coverage", optional=True),
            "action": action, "reason": reason,
            "received": _integer(row, "received", "coverage", optional=True),
            "point": _text(row, "point", "coverage", optional=True)})
        self._regions.add(region)

    # -- 查询 --------------------------------------------------------------
    @property
    def regions(self) -> list[str]:
        return sorted(self._regions)

    @property
    def audited_regions(self) -> list[str]:
        """需要按规则审计的区域；市端等共享观察点只参与事件关联。"""
        return [region for region in self.regions if region not in SHARED_POINTS]

    def policy(self, policy_id: str) -> dict:
        if policy_id not in self.policies:
            raise AcceptanceError(f"未登记的规则 {policy_id}")
        return self.policies[policy_id]


# ---------------------------------------------------------------------------
# 规则启用
# ---------------------------------------------------------------------------

def _verified_approvals(registry: Registry) -> dict[str, set[str]]:
    confirmed: dict[str, set[str]] = {}
    for approval in registry.approvals:
        if approval["state"] == "confirmed":
            confirmed.setdefault(approval["region"], set()).add(approval["revision"])
    return confirmed


def effective_revision(registry: Registry, region: str,
                       at: int | None = None) -> str | None:
    """区域在 ``at`` 时刻按核实回执实际启用的规则；不传 ``at`` 表示当前。"""
    verified = _verified_approvals(registry).get(region, set())
    chosen: tuple[int, str] | None = None
    for receipt in registry.receipts:
        if receipt["region"] != region:
            continue
        if receipt["accepted"] is not True or receipt["effective"] is None:
            continue
        if receipt["revision"] not in verified:
            continue
        if at is not None and receipt["effective"] > at:
            continue
        if chosen is None or receipt["effective"] >= chosen[0]:
            chosen = (receipt["effective"], receipt["revision"])
    return chosen[1] if chosen else None


def _existing_revision(registry: Registry, region: str) -> str | None:
    """尚未启用新版的点继续使用的既有规则。

    优先选没有被其它规则取代的非迁移规则；登记顺序靠后的视为更新。
    """
    superseded = {policy.get("supersedes") for policy in registry.policies.values()}
    superseded.discard(None)
    candidates = [policy for policy in registry.policies.values()
                  if region in policy["applies"]
                  and policy.get("scope") != MIGRATION_SCOPE
                  and policy["id"] not in superseded]
    if not candidates:
        candidates = [policy for policy in registry.policies.values()
                      if region in policy["applies"]]
    return candidates[-1]["id"] if candidates else None


def rule_in_force(registry: Registry, region: str, at: int | None = None) -> dict:
    """区域在 ``at`` 时刻生效的规则、依据与口径。"""
    revision = effective_revision(registry, region, at)
    if revision is not None:
        return {"region": region, "revision": revision, "basis": "effective",
                "policy": copy.deepcopy(registry.policy(revision))}
    revision = _existing_revision(registry, region)
    if revision is None:
        raise AcceptanceError(f"区域 {region} 没有可用的登记规则")
    return {"region": region, "revision": revision, "basis": "existing",
            "policy": copy.deepcopy(registry.policy(revision))}


def current_rule(registry: Registry, region: str) -> dict:
    """值班台查看区域当前该用哪条规则。"""
    return rule_in_force(registry, region)


def revision_at(registry: Registry, region: str, moment: int | None) -> str:
    """区域在某个历史时刻实际生效的规则；用于给出旧记录的依据。"""
    return rule_in_force(registry, region, moment)["revision"]


# ---------------------------------------------------------------------------
# 观察覆盖
# ---------------------------------------------------------------------------

def _evidence_rows(registry: Registry, region: str, service: str) -> list[dict]:
    """把覆盖样本与告警通知统一成观察证据。

    覆盖样本直接说明可观察性，权限高于由告警通知推断出的“已收到”；
    动作为 unknown 的通知按未知处理。
    """
    rows: list[dict] = []
    for row in registry.coverage:
        if row["region"] == region and row["service"] == service:
            rows.append({"id": row["id"], "interval": row["interval"],
                         "cover": row["cover"], "reason": row["reason"],
                         "received": row["received"], "kind": "observation",
                         "authority": 1})
    for notice in registry.notices:
        if notice["region"] != region or notice["service"] != service:
            continue
        if notice["action"] == "unknown":
            cover = "unknown"
            reason = notice["reason"] or "awaiting-confirmation"
        else:
            cover = "full"
            reason = None
        if notice["interval"] is None:
            continue
        rows.append({"id": notice["id"], "interval": notice["interval"],
                     "cover": cover, "reason": reason,
                     "received": notice["received"], "kind": "notice",
                     "authority": 0})
    return rows


def _assess_rows(rows: list[dict], region: str, service: str,
                 interval: tuple[int, int] | None = None) -> dict[str, Any]:
    """按观察证据计算覆盖分段；``rows`` 来自登记记录或事件关联记录。"""
    if not rows:
        return {"region": region, "service": service, "state": "not-observed",
                "observable": False, "segments": [],
                "unknown_reasons": {}, "reason": "collection-missing",
                "detail": UNKNOWN_REASONS["collection-missing"], "records": []}
    bounds = interval or (min(row["interval"][0] for row in rows),
                          max(row["interval"][1] for row in rows))
    bounds = (bounds[0], bounds[1])
    points = {bounds[0], bounds[1]}
    for row in rows:
        clipped = _clip(row["interval"], bounds)
        if clipped is not None:
            points.update(clipped)
    ordered = sorted(points)
    if len(ordered) < 2 or ordered[0] == ordered[-1]:
        # 区间没有宽度时不构成“已观察到”的证据。
        return {"region": region, "service": service, "state": "unknown",
                "observable": False, "segments": [],
                "unknown_reasons": {"collection-missing": [[ordered[0], ordered[-1]]]},
                "reason": "collection-missing",
                "detail": UNKNOWN_REASONS["collection-missing"],
                "records": sorted(row["id"] for row in rows)}
    segments: list[dict[str, Any]] = []
    for start, end in zip(ordered, ordered[1:]):
        overlapping = [row for row in rows
                       if _clip(row["interval"], (start, end)) is not None]
        if not overlapping:
            segments.append({"interval": [start, end], "state": "unknown",
                             "reason": "collection-missing",
                             "detail": UNKNOWN_REASONS["collection-missing"],
                             "records": []})
            continue
        best = max(overlapping,
                   key=lambda row: (row.get("authority", 0),
                                    COVER_RANK[row["cover"]],
                                    _arrival(row), row["id"]))
        if best["cover"] == "unknown":
            latest = max(overlapping, key=lambda row: (_arrival(row), row["id"]))
            reason = latest["reason"] or "awaiting-confirmation"
            detail = UNKNOWN_REASONS[reason]
        elif best["cover"] == "partial":
            reason = "awaiting-confirmation"
            detail = "部分覆盖，" + UNKNOWN_REASONS[reason]
        else:
            reason = None
            detail = None
        segments.append({"interval": [start, end], "state": best["cover"],
                         "reason": reason, "detail": detail,
                         "records": sorted(row["id"] for row in overlapping)})
    reasons: dict[str, list[list[int]]] = {}
    for segment in segments:
        if segment["state"] != "full":
            key = segment["reason"] or "awaiting-confirmation"
            reasons.setdefault(key, []).append(segment["interval"])
    if all(segment["state"] == "full" for segment in segments):
        state = "full"
    elif any(segment["state"] in ("full", "partial") for segment in segments):
        state = "partial"
    else:
        state = "unknown"
    reasons_out = {key: value for key, value in reasons.items()}
    return {"region": region, "service": service, "state": state,
            "observable": state == "full", "segments": segments,
            "unknown_reasons": reasons_out,
            "reason": None if state == "full" else next(iter(reasons_out), None),
            "detail": None if state == "full" else UNKNOWN_REASONS.get(
                next(iter(reasons_out), "awaiting-confirmation")),
            "records": sorted(row["id"] for row in rows)}


def assess_coverage(registry: Registry, region: str, service: str,
                    interval: tuple[int, int] | None = None) -> dict[str, Any]:
    """检查某区域某业务范围的观察覆盖，并区分未知原因。

    后到的记录可以把未知段提升为部分或完整覆盖；后到的未知记录
    不会抹掉已经确认的覆盖。没有记录的空段是未知，不是正常。
    """
    return _assess_rows(_evidence_rows(registry, region, service),
                        region, service, interval)


def unknown_samples(registry: Registry, region: str,
                    service: str | None = None) -> list[dict]:
    """列出该区域的未知样本，逐一给出三种原因之一。"""
    if service is not None:
        services = {service}
    else:
        services = {row["service"] for row in registry.coverage
                    if row["region"] == region}
        services |= {notice["service"] for notice in registry.notices
                     if notice["region"] == region and notice["service"] is not None}
    samples: list[dict] = []
    for name in sorted(services):
        assessment = assess_coverage(registry, region, name)
        if assessment["state"] == "not-observed":
            samples.append({"region": region, "service": name, "interval": None,
                            "reason": "collection-missing",
                            "detail": UNKNOWN_REASONS["collection-missing"]})
            continue
        for segment in assessment["segments"]:
            if segment["state"] == "full":
                continue
            reason = segment["reason"] or "awaiting-confirmation"
            samples.append({"region": region, "service": name,
                            "interval": segment["interval"],
                            "state": segment["state"],
                            "reason": reason,
                            "detail": UNKNOWN_REASONS[reason]})
    return samples


# ---------------------------------------------------------------------------
# 告警依据与可信关联
# ---------------------------------------------------------------------------

def _record_time(record: dict) -> int | None:
    if record.get("interval") is not None:
        return record["interval"][0]
    return record.get("recorded")


def record_revision(registry: Registry, record: dict) -> str | None:
    """记录登记时的规则依据；新版本不改变已发出的旧依据。

    未写明版本且缺少时间的记录无法判定当时依据，保留为未知，不借用当前版本。
    """
    if record.get("revision") is not None:
        return record["revision"]
    if record["region"] in SHARED_POINTS:
        return None
    moment = _record_time(record)
    if moment is None or record["region"] not in registry._regions:
        return None
    return revision_at(registry, record["region"], moment)


def _event_records(registry: Registry) -> list[dict]:
    records = [alert for alert in registry.alerts if alert["event"] is not None]
    records.extend(notice for notice in registry.notices
                   if notice["event"] is not None)
    return records


def resolve_record_basis(registry: Registry) -> dict[str, str | None]:
    """为每条告警/通知确定登记依据；共享观察点从可信关联中借用。"""
    records = _event_records(registry)
    all_records = records + [alert for alert in registry.alerts
                             if alert["event"] is None]
    bases = {record["id"]: record_revision(registry, record)
             for record in all_records}
    for record in records:
        if bases.get(record["id"]) is not None:
            continue
        for other in records:
            if other is record or bases.get(other["id"]) is None:
                continue
            if (other.get("event") == record.get("event")
                    and other.get("service") == record.get("service")
                    and other.get("interval") == record.get("interval")):
                bases[record["id"]] = bases[other["id"]]
                break
    return bases


def _same_device(left: dict, right: dict) -> bool:
    return (left.get("device") is None or right.get("device") is None
            or left["device"] == right["device"])


def trusted_link(left: dict, right: dict,
                 bases: dict[str, str | None] | None = None) -> tuple[bool, str]:
    """判断两条记录是否可信地指向同一事件，返回 (是否可信, 理由)。

    可信关联要求事件相同、设备不冲突、规则依据不冲突；区间重叠时才
    视为同一条告警的副本。区间不重叠的作为互补线索分别保留。
    """
    bases = bases or {}
    if left["id"] == right["id"]:
        return False, "same-record"
    if left.get("event") is None or left.get("event") != right.get("event"):
        return False, "different-event"
    if (left.get("service") and right.get("service")
            and left["service"] != right["service"]):
        return False, "different-service"
    if not _same_device(left, right):
        return False, "different-device"
    left_point = left.get("point") or left["region"]
    right_point = right.get("point") or right["region"]
    if left_point == right_point:
        # 同一个观察点上的两条记录不是跨点副本，不能凭区间相同就去重。
        return False, "same-observation-point"
    left_basis = bases.get(left["id"], left.get("revision"))
    right_basis = bases.get(right["id"], right.get("revision"))
    if left_basis and right_basis and left_basis != right_basis:
        return False, "basis-conflict"
    left_interval = left.get("interval")
    right_interval = right.get("interval")
    if (left_interval is not None and right_interval is not None
            and not _overlaps(left_interval, right_interval)):
        return False, "complementary-segment"
    return True, "correlated"


def deduplicate(registry: Registry) -> dict[str, Any]:
    """事件级去重。

    只有可信关联成立的两条记录才标为副本；依据冲突或缺一段的记录保留为
    互补线索。无论哪种情况，同一事件在汇总里只计一次。
    """
    records = _event_records(registry)
    bases = resolve_record_basis(registry)
    by_event: dict[str, list[dict]] = {}
    for record in records:
        by_event.setdefault(record["event"], []).append(record)
    groups: list[dict] = []
    duplicate_ids: set[str] = set()
    retained_ids: set[str] = set()
    unlinked: list[dict] = []
    for event_id in sorted(by_event):
        # 保留县网自己的记录作为代表，共享观察点上的副本向后靠。
        event_records = sorted(
            by_event[event_id],
            key=lambda row: (row["region"] in SHARED_POINTS, row["id"]))
        retained: list[dict] = []
        duplicates: list[dict] = []
        for record in event_records:
            match = None
            for existing in retained:
                linked, why = trusted_link(existing, record, bases)
                if linked:
                    match = (existing, why)
                    break
            if match is None:
                retained.append(record)
            else:
                duplicates.append({"id": record["id"],
                                   "duplicate_of": match[0]["id"],
                                   "reason": match[1],
                                   "revision": bases.get(record["id"]),
                                   "region": record["region"]})
                duplicate_ids.add(record["id"])
        retained_ids.update(record["id"] for record in retained)
        for record in retained[1:]:
            linked, why = trusted_link(retained[0], record, bases)
            if not linked and why == "complementary-segment":
                unlinked.append({"event": event_id, "id": record["id"],
                                 "with": retained[0]["id"], "reason": why})
        groups.append({"event": event_id,
                       "retained": [{"id": record["id"],
                                     "region": record["region"],
                                     "revision": bases.get(record["id"]),
                                     "interval": record.get("interval"),
                                     "kind": record["kind"]}
                                    for record in retained],
                       "duplicates": duplicates,
                       "counted_once": True})
    return {"events": groups, "event_count": len(groups),
            "records": len(records), "retained_ids": sorted(retained_ids),
            "duplicate_ids": sorted(duplicate_ids), "unlinked": unlinked,
            "bases": bases}


def historical_alerts(registry: Registry) -> list[dict]:
    """已发出的告警及其旧规则依据，原样保留。"""
    bases = resolve_record_basis(registry)
    result = []
    for record in registry.alerts + [notice for notice in registry.notices
                                     if notice["event"] is not None]:
        revision = bases.get(record["id"])
        if revision is not None:
            policy = registry.policy(revision)
            unit, protected = policy["unit"], copy.deepcopy(policy["protected"])
        else:
            unit, protected = None, []
        result.append({"id": record["id"], "region": record["region"],
                       "event": record["event"], "revision": revision,
                       "unit": unit, "protected": protected,
                       "interval": list(record["interval"])
                       if record["interval"] else None,
                       "recorded": record.get("recorded", record.get("received"))})
    return sorted(result, key=lambda row: row["id"])


# ---------------------------------------------------------------------------
# 事件审计
# ---------------------------------------------------------------------------

def _event_records_for(registry: Registry, region: str, event_id: str) -> list[dict]:
    return [record for record in _event_records(registry)
            if record["event"] == event_id and record["region"] == region]


def _event_interval(records: list[dict]) -> tuple[int, int] | None:
    intervals = [record["interval"] for record in records
                 if record["interval"] is not None]
    if not intervals:
        return None
    return (min(item[0] for item in intervals), max(item[1] for item in intervals))


def _scope_in_event(records: list[dict], scope: str) -> list[dict]:
    return [record for record in records
            if record.get("service") == scope or record.get("scope") == scope]


def _assess_event_scope(registry: Registry, region: str, event_id: str,
                        records: list[dict], scope: str,
                        interval: tuple[int, int] | None) -> dict[str, Any]:
    """按事件窗口内该业务范围的全部证据判断是否已确认。

    事件记录本身证明其区间被观察到；区域内同业务的观察样本用于
    暴露窗口内缺失的一段。未观察到的范围保持未知，不视为正常。
    """
    evidence = _scope_in_event(records, scope)
    rows: list[dict] = []
    for record in evidence:
        if record["interval"] is None:
            continue
        if record.get("action") == "unknown":
            cover = "unknown"
            reason = record.get("reason") or "awaiting-confirmation"
        else:
            cover = "full"
            reason = None
        rows.append({"id": record["id"], "interval": record["interval"],
                     "cover": cover, "reason": reason,
                     "received": record.get("received"), "authority": 0})
    for sample in _evidence_rows(registry, region, scope):
        if interval is None:
            continue
        clipped = _clip(sample["interval"], interval)
        if clipped is None:
            continue
        rows.append(dict(sample, interval=clipped))
    assessment = _assess_rows(rows, region, scope, interval)
    if not evidence:
        return {"scope": scope, "confirmed": False, "state": "unknown",
                "reason": "collection-missing",
                "detail": "事件记录中没有该业务范围的告警",
                "evidence": [], "coverage": assessment["state"]}
    if assessment["state"] != "full":
        reason = assessment.get("reason") or "awaiting-confirmation"
        return {"scope": scope, "confirmed": False, "state": "unknown",
                "reason": reason,
                "detail": UNKNOWN_REASONS.get(
                    reason, UNKNOWN_REASONS["awaiting-confirmation"]),
                "evidence": [item["id"] for item in evidence],
                "coverage": assessment["state"]}
    return {"scope": scope, "confirmed": True, "state": "confirmed",
            "reason": None, "detail": None,
            "evidence": [item["id"] for item in evidence],
            "coverage": assessment["state"]}


def audit_event(registry: Registry, region: str, event_id: str) -> dict[str, Any]:
    """审计单个事件，按事件自己的登记依据判断，不用新规则改写旧事件。"""
    records = _event_records_for(registry, region, event_id)
    if not records:
        raise AcceptanceError(f"区域 {region} 没有事件 {event_id} 的记录")
    bases = resolve_record_basis(registry)
    revisions = sorted({bases.get(record["id"]) for record in records
                        if bases.get(record["id"]) is not None})
    scopes: set[str] = set()
    for revision in revisions:
        scopes.update(registry.policy(revision)["protected"])
    for record in records:
        if record.get("service") is not None:
            scopes.add(record["service"])
    interval = _event_interval(records)
    assessments = [_assess_event_scope(registry, region, event_id, records,
                                       scope, interval)
                   for scope in sorted(scopes)]
    return {"region": region, "event": event_id,
            "revisions": revisions, "bases_conflict": len(revisions) > 1,
            "records": [record["id"] for record in records],
            "scopes": assessments}


def audit_region(registry: Registry, region: str) -> dict[str, Any]:
    """按已核实实际启用范围审计区域；其它业务仍各自审计。"""
    current = current_rule(registry, region)
    protected = current["policy"]["protected"]
    event_ids = sorted({record["event"] for record in _event_records(registry)
                        if record["region"] == region})
    events = [audit_event(registry, region, event_id) for event_id in event_ids]
    services = {row["service"] for row in registry.coverage
                if row["region"] == region}
    services |= {notice["service"] for notice in registry.notices
                 if notice["region"] == region and notice["service"] is not None}
    services |= set(protected)
    services.add(DEFAULT_SERVICE)
    coverage = {service: assess_coverage(registry, region, service)
                for service in sorted(services)}
    holds = [{"service": service, "reason": report["reason"],
              "detail": report["detail"]}
             for service, report in coverage.items() if not report["observable"]]
    samples = []
    for service in sorted(services):
        samples.extend(unknown_samples(registry, region, service))
    return {"region": region, "current": current, "events": events,
            "coverage": coverage, "holds": holds,
            "alerts": [row for row in historical_alerts(registry)
                       if row["region"] == region],
            "unknown_samples": samples}


# ---------------------------------------------------------------------------
# 换版验收与启用
# ---------------------------------------------------------------------------

def _scope_evidence(registry: Registry, region: str, scope: str) -> list[dict]:
    evidence: list[dict] = []
    for alert in registry.alerts:
        if alert["region"] == region and alert.get("service") == scope:
            evidence.append(alert)
    for notice in registry.notices:
        if notice["region"] != region:
            continue
        if notice["event"] is not None and notice.get("service") == scope:
            evidence.append(notice)
        elif notice.get("action") is not None and notice.get("scope") == scope:
            evidence.append(notice)
    return evidence


def _scope_ready(registry: Registry, region: str, revision: str,
                 scope: str) -> dict[str, Any]:
    policy = registry.policy(revision)
    evidence = _scope_evidence(registry, region, scope)
    coverage = assess_coverage(registry, region, scope)
    base = {"scope": scope, "revision": policy["id"],
            "evidence": [record["id"] for record in evidence],
            "coverage": coverage["state"]}
    if coverage["state"] == "not-observed" and not evidence:
        return {**base, "satisfied": False, "state": "unknown",
                "reason": "collection-missing",
                "detail": UNKNOWN_REASONS["collection-missing"]}
    if coverage["state"] not in ("full", "not-observed"):
        return {**base, "satisfied": False, "state": coverage["state"],
                "reason": coverage.get("reason") or "awaiting-confirmation",
                "detail": coverage.get("detail")}
    if not evidence:
        # 覆盖完整但还没有该业务范围的告警样本：仍需值班员确认后才能启用。
        return {**base, "satisfied": False, "state": "unknown",
                "reason": "awaiting-confirmation",
                "detail": "尚无该业务范围的告警样本，" + UNKNOWN_REASONS["awaiting-confirmation"]}
    for record in evidence:
        if record.get("action") == "unknown":
            reason = record.get("reason") or "awaiting-confirmation"
            return {**base, "satisfied": False, "state": "unknown",
                    "reason": reason, "detail": UNKNOWN_REASONS[reason]}
    return {**base, "satisfied": True, "state": "confirmed",
            "reason": None, "detail": None}


def migration_readiness(registry: Registry, region: str, revision: str) -> dict[str, Any]:
    """依据独立核验记录检查新规则各保护范围的告警与必要覆盖。"""
    policy = registry.policy(revision)
    if region not in policy["applies"]:
        raise AcceptanceError(f"规则 {revision} 不适用于区域 {region}")
    scopes = [_scope_ready(registry, region, revision, scope)
              for scope in policy["protected"]]
    unmet = [scope for scope in scopes if not scope["satisfied"]]
    return {"region": region, "revision": revision, "scopes": scopes,
            "ready": not unmet,
            "blocked_by": [scope["scope"] for scope in unmet],
            "decision": "apply" if not unmet else "hold"}


def _maintenance_hint(reason: str | None) -> str:
    if reason == "device-not-emitted":
        return "核对设备是否已发出样本，恢复后补采"
    if reason == "collection-missing":
        return "检查采集链路和缺失时段，补齐记录"
    return "向值班员确认缺失段后再评估启用"


def rollout_decisions(registry: Registry) -> list[dict]:
    """待启用版本逐区域给出启用或暂缓，并附维护线索。"""
    decisions = []
    for region in registry.audited_regions:
        current = current_rule(registry, region)
        pending = [policy for policy in registry.policies.values()
                   if region in policy["applies"]
                   and policy["id"] != current["revision"]
                   and policy.get("scope") == MIGRATION_SCOPE]
        for policy in pending:
            readiness = migration_readiness(registry, region, policy["id"])
            entry = {"region": region, "revision": policy["id"],
                     "current": current["revision"],
                     "decision": readiness["decision"],
                     "blocked_by": readiness["blocked_by"],
                     "maintenance": []}
            if readiness["decision"] == "hold":
                for scope in readiness["scopes"]:
                    if scope["satisfied"]:
                        continue
                    entry["maintenance"].append({
                        "scope": scope["scope"], "reason": scope["reason"],
                        "detail": scope["detail"],
                        "hint": _maintenance_hint(scope["reason"])})
                entry["next_batch"] = "held"
            decisions.append(entry)
    return decisions


def can_enable(registry: Registry, region: str, revision: str) -> dict[str, Any]:
    """按已核实实际启用范围判断新规则当前是否生效。"""
    readiness = migration_readiness(registry, region, revision)
    effective = effective_revision(registry, region)
    return {"region": region, "revision": revision, "effective": effective,
            "verified": effective == revision, "readiness": readiness,
            "decision": readiness["decision"]}


# ---------------------------------------------------------------------------
# 值班台操作
# ---------------------------------------------------------------------------

def submit_approval(registry: Registry, region: str, revision: str,
                    state: str = "submitted") -> dict:
    """提交区域批准；核实前不改变实际启用范围。"""
    policy = registry.policy(revision)
    if region not in policy["applies"]:
        raise AcceptanceError(f"规则 {revision} 不适用于区域 {region}")
    if state not in APPROVAL_STATES:
        raise AcceptanceError(f"state 不在 {APPROVAL_STATES}")
    record = {"id": f"approve-{region}-{revision}-{len(registry.approvals)}",
              "region": region, "revision": revision, "state": state}
    registry.approvals.append(record)
    registry._regions.add(region)
    return record


def confirm_approval(registry: Registry, region: str, revision: str) -> dict:
    """核实该区域最近一次提交的同版本批准。"""
    for approval in reversed(registry.approvals):
        if approval["region"] != region or approval["revision"] != revision:
            continue
        if approval["state"] == "rejected":
            raise AcceptanceError(f"批准 {approval['id']} 已被拒绝，不能核实")
        approval["state"] = "confirmed"
        return approval
    raise AcceptanceError(f"区域 {region} 没有待核实的 {revision} 批准")


def receive_receipt(registry: Registry, region: str, revision: str,
                    effective: int | None, accepted: bool = True) -> dict:
    """登记随后收到的区域回执；只有已核实批准 + 已接受 + 有实际启用时间才生效。"""
    policy = registry.policy(revision)
    if region not in policy["applies"]:
        raise AcceptanceError(f"规则 {revision} 不适用于区域 {region}")
    if effective is not None and not _is_int(effective):
        raise AcceptanceError("实际启用时间需要整数")
    if not accepted and effective is not None:
        raise AcceptanceError("未接受的回执不应有实际启用时间")
    record = {"id": f"ack-{region}-{revision}-{len(registry.receipts)}",
              "region": region, "revision": revision,
              "accepted": accepted, "effective": effective}
    registry.receipts.append(record)
    registry._regions.add(region)
    return record


# ---------------------------------------------------------------------------
# 总览
# ---------------------------------------------------------------------------

def build_report(registry: Registry) -> dict[str, Any]:
    dedup = deduplicate(registry)
    return {
        "regions": {region: audit_region(registry, region)
                    for region in registry.audited_regions},
        "dedup": {"event_count": dedup["event_count"],
                  "events": dedup["events"],
                  "unlinked": dedup["unlinked"]},
        "rollout": rollout_decisions(registry),
    }


def _parse_region_revision(value: str) -> tuple[str, str]:
    parts = value.split(":", 1)
    if len(parts) != 2 or not all(parts):
        raise argparse.ArgumentTypeError("需要 区域:规则")
    return parts[0], parts[1]


def _parse_receipt(value: str) -> tuple[str, str, int]:
    parts = value.split(":")
    if len(parts) != 3 or not all(parts):
        raise argparse.ArgumentTypeError("需要 区域:规则:实际启用时间")
    try:
        return parts[0], parts[1], int(parts[2])
    except ValueError as error:
        raise argparse.ArgumentTypeError("实际启用时间需要整数") from error


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--records", type=Path,
                        default=Path(__file__).with_name("records"))
    parser.add_argument("--region", help="只审计该区域")
    parser.add_argument("--approve", action="append", default=[],
                        type=_parse_region_revision,
                        help="提交区域批准：区域:规则（可重复）")
    parser.add_argument("--confirm", action="append", default=[],
                        type=_parse_region_revision,
                        help="核实区域批准：区域:规则（可重复）")
    parser.add_argument("--receipt", action="append", default=[],
                        type=_parse_receipt,
                        help="登记回执：区域:规则:实际启用时间（可重复）")
    parser.add_argument("--readiness", action="append", default=[],
                        type=_parse_region_revision, metavar="区域:规则",
                        help="查看指定区域对某规则的换版验收结果（可重复）")
    args = parser.parse_args(argv)
    try:
        sources = load_sources(args.records)
        registry = Registry(sources)
        for region, revision in args.approve:
            submit_approval(registry, region, revision)
        for region, revision in args.confirm:
            confirm_approval(registry, region, revision)
        for region, revision, effective in args.receipt:
            receive_receipt(registry, region, revision, effective)
        if args.readiness:
            result = {"readiness": [can_enable(registry, region, revision)
                                    for region, revision in args.readiness]}
        elif args.region:
            result = audit_region(registry, args.region)
        else:
            result = build_report(registry)
    except (AcceptanceError, ValueError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
