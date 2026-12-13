"""NETCONF evidence for the CONF v11.00 §3.3.2 functional test."""

from dataclasses import dataclass
from datetime import datetime
from math import floor
from queue import SimpleQueue
from threading import Event, Thread
from time import monotonic

from lxml import etree
from ncclient.operations.errors import TimeoutExpiredError

from ..session import ConsoleContext
from ..trace import redact_secrets
from . import raw_rpc
from .events import NOTIFICATION_NS
from .model import NC, EditError

SYNC_NS = "urn:o-ran:sync:1.0"
POLL_PERIOD = 1.0
EVENT_LEAVES = {
    "synchronization-state-change": "sync-state",
    "ptp-state-change": "ptp-state",
    "synce-state-change": "synce-state",
}
SYNC_FILTER = f"""<sync xmlns="{SYNC_NS}">
  <sync-status><sync-state/></sync-status>
  <ptp-config><ptp-profile/><accepted-clock-classes/></ptp-config>
  <synce-config><acceptance-list-of-ssm/></synce-config>
  <ptp-status>
    <lock-state/>
    <sources><local-port-number/><state/><clock-class/></sources>
  </ptp-status>
  <synce-status/>
</sync>"""

# CONF §3.3.2, tables 3.3.2-1 through -3. Steps 5, 7 and 8 include
# SyncE stimuli only when the test setup supports SyncE.
PTP_STIMULUS = (
    "啟動 · 不送 PTP", "正常 · clockClass 6",
    "降級 · clockClass 在允收範圍內", "降級 · clockClass 超出允收範圍",
    "降級 · clockClass 超出允收範圍", "恢復正常 · clockClass 6",
    "正常 · clockClass 6", "正常 · clockClass 6",
    "恢復正常 · clockClass 6", "S-Plane 中斷 · 不送 PTP",
)
SYNCE_STIMULUS = (
    "啟動 · 不送 SSM", "正常 QL", "正常 QL", "正常 QL", "QL 超出允收範圍",
    "恢復正常 QL", "QL 在允收範圍內", "QL 超出允收範圍",
    "恢復正常 QL", "S-Plane 中斷 · 不送 SSM",
)


@dataclass(frozen=True)
class Expected:
    sync_state: str
    ptp_lock: str
    ptp_state: str
    clock_class: str
    synce_lock: str = ""
    synce_state: str = ""
    quality_level: str = ""


@dataclass(frozen=True)
class ConfStep:
    number: int = 1
    synce: bool = False

    @property
    def expected(self):
        step = self.number
        holdover = "HOLDOVER → FREERUN，或直接 FREERUN"
        if self.synce:
            holdover = "LOCKED，或 " + holdover
        if step == 1:
            ptp = ("FREERUN", "UNLOCKED", "DISABLED", "255")
        elif step in (4, 5):
            ptp = (holdover, "LOCKED / UNLOCKED", "NOK", "CUSM-E 送出的 clockClass")
        elif step == 10:
            ptp = (holdover, "UNLOCKED", "DISABLED", "255")
        else:
            sync = "依 DUT 實作（LOCKED，或 HOLDOVER → FREERUN）" if self.synce and step == 8 else "LOCKED"
            clock = "CUSM-E 送出的 clockClass" if step == 3 else "6"
            ptp = (sync, "LOCKED", "PARENT", clock)

        if not self.synce:
            return Expected(*ptp)
        if step in (1, 10):
            synce = ("UNLOCKED", "DISABLED", "依 DUT 實作")
        elif step in (5, 8):
            synce = ("依 DUT 實作", "NOK", "依 DUT 實作")
        else:
            state = "PARENT" if step == 4 else "PARENT / OK"
            synce = ("LOCKED", state, "CUSM-E 送出的 QL")
        return Expected(*ptp, *synce)


@dataclass(frozen=True)
class Source:
    port: str
    state: str
    value: str
    ssm: str = ""
    enhanced_ssm: str = ""


@dataclass(frozen=True)
class SyncStatus:
    sync_state: str
    ptp_lock: str
    ptp_sources: tuple[Source, ...]
    synce_lock: str
    synce_sources: tuple[Source, ...]
    ptp_profile: str = ""
    accepted_classes: tuple[int, ...] = ()
    accepted_ssm: tuple[str, ...] = ()

    def ptp_reference(self, expected_state: str):
        """Pick the first matching source in the NETCONF reply, per §3.3.2 D."""
        source = next((row for row in self.ptp_sources if row.state == expected_state), None)
        if source is None:
            # Preserve missing PTP data as missing. 255 is a test-derived
            # value when the DUT reports PTP status but no matching port.
            return "", "255" if self.ptp_lock or self.ptp_sources else ""
        return source.port, "255" if source.state == "DISABLED" else source.value


def sync_tag(name):
    return f"{{{SYNC_NS}}}{name}"


def leaf(node, name):
    return node.findtext(sync_tag(name), "").strip() if node is not None else ""


def parse_status(xml):
    root = raw_rpc.parse_xml(xml)
    sync = root.find(f"{{{NC}}}data/{sync_tag('sync')}")
    if sync is None:
        raise EditError("NETCONF 回應未包含 o-ran-sync:sync。")
    ptp = sync.find(sync_tag("ptp-status"))
    synce = sync.find(sync_tag("synce-status"))

    def sources(status, value):
        if status is None:
            return ()
        return tuple(
            Source(leaf(source, "local-port-number"), leaf(source, "state"), leaf(source, value),
                   leaf(source, "ssm-quality-level"), leaf(source, "enhanced-ssm-code"))
            for source in status.findall(sync_tag("sources"))
        )

    # Earlier o-ran-sync revisions used a leaf-list for accepted-clock-classes.
    ptp_config = sync.find(sync_tag("ptp-config"))
    classes = []
    for node in sync.findall(f"{sync_tag('ptp-config')}/{sync_tag('accepted-clock-classes')}"):
        text = leaf(node, "clock-classes") or (node.text or "").strip()
        if text.isdecimal() and len(text) <= 3 and int(text) <= 255:
            classes.append(int(text))
    ssm_values = [(node.text or "").strip().upper() for node in sync.findall(
        f"{sync_tag('synce-config')}/{sync_tag('acceptance-list-of-ssm')}")]
    sync_state = leaf(sync.find(sync_tag("sync-status")), "sync-state")
    return SyncStatus(sync_state, leaf(ptp, "lock-state"), sources(ptp, "clock-class"),
                      leaf(synce, "lock-state"), sources(synce, "quality-level"),
                      leaf(ptp_config, "ptp-profile"), tuple(sorted(set(classes))), tuple(sorted(set(filter(None, ssm_values)))))


def parse_events(xml):
    root = raw_rpc.parse_xml(xml)
    if root.tag != f"{{{NOTIFICATION_NS}}}notification":
        return
    event_time = root.findtext(f"{{{NOTIFICATION_NS}}}eventTime", "")
    for name, field in EVENT_LEAVES.items():
        event = root.find(sync_tag(name))
        if event is not None:
            yield name, leaf(event, field), event_time


def subscription_rpc():
    return raw_rpc.subscription_rpc({
        "stream_name": "NETCONF",
        "filter": ("subtree", [etree.Element(sync_tag(name), nsmap={None: SYNC_NS}) for name in EVENT_LEAVES]),
    })


def stamp():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


class SyncMonitor:
    """Read on the primary session and subscribe on a second NETCONF session.

    The two workers communicate through a queue and own no Qt objects. The
    filtered subscription stays independent of other Notification consumers.
    """

    def __init__(self, context):
        self.settings = context.settings.copy(raw_file=None)
        self.manager = context.require_manager()
        self.updates = SimpleQueue()
        self.cancel = Event()
        self.workers = (
            Thread(target=self._poll, name="conf-332-poll", daemon=True),
            Thread(target=self._subscribe, name="conf-332-notify", daemon=True),
        )

    @property
    def running(self):
        return any(worker.is_alive() for worker in self.workers)

    def start(self):
        for worker in self.workers:
            worker.start()

    def stop(self):
        self.cancel.set()

    def join(self):
        for worker in self.workers:
            worker.join()

    def _emit(self, kind, payload):
        if not self.cancel.is_set():
            self.updates.put((kind, stamp(), payload))

    def _error(self, exc):
        message = redact_secrets(str(exc))
        for secret in (self.settings.password, self.settings.key_passphrase,
                       self.settings.jump_password, self.settings.jump_passphrase):
            if isinstance(secret, str) and secret:
                message = message.replace(secret, "***REDACTED***")
        return message

    def _poll(self):
        due = monotonic()
        while not self.cancel.is_set() and self.manager.connected:
            started = monotonic()
            xml = ""
            try:
                xml = self.manager.get(filter=("subtree", SYNC_FILTER)).xml
                status = parse_status(xml)
                self._emit("sample", (status, xml, round((monotonic() - started) * 1000)))
            except TimeoutExpiredError as exc:
                self._emit("poll_timeout", (self._error(exc), xml))
                return
            except Exception as exc:
                self._emit("poll_error", (self._error(exc), xml))
            # Keep the scheduled cadence and skip slots missed by a slow RPC.
            # Only one poll request may be outstanding.
            due += POLL_PERIOD
            now = monotonic()
            if due < now:
                due += (floor((now - due) / POLL_PERIOD) + 1) * POLL_PERIOD
            self.cancel.wait(due - now)

    def _subscribe(self):
        if not any(":notification:" in str(cap) for cap in self.manager.server_capabilities):
            self._emit("subscription_error", "DUT 未宣告 RFC 5277 Notification capability。")
            return
        subscriber = ConsoleContext(self.settings)
        try:
            if self.cancel.is_set():
                return
            if self.settings.call_home:
                manager = subscriber.listen(
                    cancel_event=self.cancel,
                    on_waiting=lambda addr: self._emit("subscription_status", f"等候第二條 Call Home 連線 · {addr}"),
                )
            else:
                manager = subscriber.connect()
            if self.cancel.is_set():
                return
            reply = manager.xrpc(subscription_rpc().rpc)
            if not reply.ok:
                raise EditError("DUT 未接受同步通知訂閱。")
            self._emit("subscribed", str(manager.session_id))
            while not self.cancel.is_set() and manager.connected:
                item = manager.take_notification(block=True, timeout=0.25)
                if item is None:
                    continue
                xml = item.notification_xml
                try:
                    for name, value, event_time in parse_events(xml):
                        self._emit("notification", (name, value, event_time, xml))
                except (ValueError, etree.XMLSyntaxError, EditError) as exc:
                    self._emit("notification_error", self._error(exc))
            self._emit("subscription_error", "同步通知 session 已中斷。")
        except Exception as exc:
            self._emit("subscription_error", self._error(exc))
        finally:
            try:
                subscriber.close(graceful_timeout=1.5)
            except Exception as exc:
                self._emit("subscription_error", self._error(exc))
