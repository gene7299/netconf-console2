"""Infer CONF 3.3.2 steps from the DUT's operational data and observed order."""

from dataclasses import dataclass

from .sync_test import ConfStep, Source, SyncStatus

LOCK_STATES = ("LOCKED", "UNLOCKED")
DEGRADED_STATES = ("HOLDOVER", "FREERUN")
NOMINAL_STEPS = (2, 6, 9)


@dataclass(frozen=True)
class StepAssessment:
    candidates: tuple[int, ...] = ()
    inferred: int | None = None
    message: str = "等候第一次 NETCONF 讀回"

    @property
    def number(self):
        if self.inferred is not None:
            return self.inferred
        return self.candidates[0] if len(self.candidates) == 1 else None

    def ptp_reference(self, status: SyncStatus, synce: bool):
        steps = (self.number,) if self.number is not None else self.candidates
        states = {ConfStep(step, synce).expected.ptp_state for step in steps}
        return status.ptp_reference(next(iter(states))) if len(states) == 1 else ("", "")


def _source(rows, state):
    return next((row for row in rows if row.state == state), None)


def _value(source, maximum):
    if source is None or not source.value.isdecimal() or len(source.value) > 3:
        return None
    value = int(source.value)
    return value if value <= maximum else None


def _disabled(lock, rows):
    return lock == "UNLOCKED" and bool(rows) and all(row.state == "DISABLED" for row in rows)


def _ptp_accepted(status, value):
    return value is not None and (not status.accepted_classes or value in status.accepted_classes)


def _synce_accepted(status, source):
    # Numerical SSM codes are not an ordering of QL. Compare the symbolic
    # value when available, or use the RU's PARENT/OK status.
    if status.synce_lock != "LOCKED" or _value(source, 15) is None:
        return False
    return not source.ssm or not status.accepted_ssm or source.ssm.upper() in status.accepted_ssm


def _matches(status: SyncStatus, synce: bool):
    """Compare one read against tables 3.3.2-2 and -3."""
    sync = status.sync_state.replace("-", "")
    if not sync or status.ptp_lock not in LOCK_STATES or not any(row.state for row in status.ptp_sources):
        return (), None, "資料不足 · 等候 sync-state、PTP lock-state 與來源狀態"
    if status.ptp_profile == "G_8275_2":
        return (), None, "目前 PTP profile 為 G.8275.2 · 本測試使用 G.8275.1"
    if synce and not any(row.state for row in status.synce_sources):
        return (), None, "資料不足 · 等候 SyncE 來源狀態"

    parent = _value(_source(status.ptp_sources, "PARENT"), 254)
    nok = _value(_source(status.ptp_sources, "NOK"), 254)
    parent_locked = status.ptp_lock == "LOCKED" and _ptp_accepted(status, parent)
    ptp_rejected = nok is not None and (not status.accepted_classes or nok not in status.accepted_classes)
    ptp_disabled = _disabled(status.ptp_lock, status.ptp_sources)

    synce_parent = _source(status.synce_sources, "PARENT")
    synce_reference = synce_parent or _source(status.synce_sources, "OK")
    synce_accepted = _synce_accepted(status, synce_reference)
    synce_disabled = _disabled(status.synce_lock, status.synce_sources)
    synce_rejected = _source(status.synce_sources, "NOK") is not None

    candidates = []
    interrupted = DEGRADED_STATES + (("LOCKED",) if synce else ())
    if ptp_disabled and (not synce or synce_disabled):
        if sync == "FREERUN":
            candidates.append(1)
        if sync in interrupted:
            candidates.append(10)
    if parent_locked and sync == "LOCKED" and (not synce or synce_accepted):
        if parent == 6:
            candidates.extend((2, 6, 7, 9) if synce else (2, 6, 7, 8, 9))
        else:
            candidates.append(3)
    if ptp_rejected and sync in interrupted:
        if not synce or (synce_accepted and synce_parent is not None):
            candidates.append(4)
        if not synce or synce_rejected:
            candidates.append(5)
    if synce and parent_locked and parent == 6 and synce_rejected and sync in interrupted:
        candidates.append(8)

    if not candidates:
        if any(row.state in ("PARENT", "NOK") for row in status.ptp_sources) and parent is None and nok is None:
            message = "資料不足 · PTP 來源缺少有效的 clock-class"
        elif synce and synce_reference and _value(synce_reference, 15) is None:
            message = "資料不足 · SyncE 來源缺少有效的 quality-level"
        else:
            message = "目前回報尚無相符步驟 · 等候狀態穩定或核對來源允收設定"
        return (), None, message
    return tuple(sorted(candidates)), synce_reference if synce and synce_accepted else None, ""


@dataclass(frozen=True)
class QualityReference:
    source: Source
    accepted_ssm: tuple[str, ...]

    def same_quality(self, other):
        if not self.source.port or self.source.port != other.source.port or self.accepted_ssm != other.accepted_ssm:
            return None
        if _value(self.source, 15) != _value(other.source, 15):
            return False
        for key in ("ssm", "enhanced_ssm"):
            left, right = getattr(self.source, key), getattr(other.source, key)
            if bool(left) != bool(right):
                return None
            if left.upper() != right.upper():
                return False
        return True


class ConfStepDetector:
    """Keep only positive evidence from this monitoring run."""

    def __init__(self, synce: bool):
        self.synce = synce
        self.saw_source = False
        self.last_match = StepAssessment()
        self.nominal_ql = None

    def observe(self, status: SyncStatus) -> StepAssessment:
        matches, synce_source, issue = _matches(status, self.synce)
        source_seen = self.saw_source
        self.saw_source |= any(row.state in ("PARENT", "OK", "NOK")
                               and _value(row, 254) is not None for row in status.ptp_sources)
        if not matches:
            return StepAssessment(message=issue)

        quality_reason = ""
        quality = QualityReference(synce_source, status.accepted_ssm) if synce_source is not None else None
        if self.synce and 7 in matches and quality is not None:
            same_ql = self.nominal_ql.same_quality(quality) if self.nominal_ql is not None else None
            if same_ql is True:
                matches = tuple(step for step in matches if step != 7)
                quality_reason = f"SyncE port {quality.source.port} 符合本輪觀察到的正常 QL"
            elif same_ql is False:
                matches = tuple(step for step in matches if step not in NOMINAL_STEPS)
                quality_reason = f"SyncE port {quality.source.port} 的 QL 偏離正常基準，來源仍被接受"
            elif quality.source.ssm and status.accepted_ssm == (quality.source.ssm.upper(),):
                matches = tuple(step for step in matches if step != 7)
                quality_reason = "SyncE 來源回報唯一設定允收的 SSM"

        previous = self.last_match.candidates
        nominal_candidates = (2, 6, 7, 9) if self.synce else (2, 6, 7, 8, 9)
        nominal_transition = all(step in nominal_candidates for step in matches)
        inferred = None
        if matches == (1, 10) and source_seen:
            inferred = 10
            message = "本輪先觀察到有效 PTP 來源，接著讀到訊號中斷"
        elif len(matches) == 1:
            message = quality_reason or "目前回報符合此步驟的規格條件"
        elif previous == matches and self.last_match.inferred is not None:
            inferred = self.last_match.inferred
            message = self.last_match.message
        elif nominal_transition and previous == (1, 10) and not source_seen and 2 in matches:
            inferred, message = 2, "本輪首次從無訊號進入正常鎖定，依測試順序推定"
        elif nominal_transition and previous in ((4,), (5,), (4, 5)) and 6 in matches:
            inferred, message = 6, "超出允收範圍後恢復正常，依測試順序推定"
        elif nominal_transition and previous == (8,) and 9 in matches:
            inferred, message = 9, "SyncE 超出允收範圍後恢復，依測試順序推定"
        else:
            message = quality_reason or "目前回報可對應多個步驟，等待可區分的狀態變化"

        result = StepAssessment(matches, inferred, message)
        if quality is not None and (matches in ((3,), (4,)) or inferred == 2):
            self.nominal_ql = quality
        self.last_match = result
        return result
