"""Dedicated CONF 3.3.2 monitoring workspace."""

import json
from dataclasses import asdict
from pathlib import Path
from queue import Empty

from PySide6.QtCore import QSize, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
    QPlainTextEdit, QPushButton, QSplitter, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from . import raw_rpc
from .sync_inference import ConfStepDetector, StepAssessment
from .sync_test import ConfStep, PTP_STIMULUS, SYNCE_STIMULUS, Source, SyncMonitor, stamp

SAMPLE_LIMIT = 3600
EVENT_LIMIT = 1000
VALUE_ROLE = Qt.ItemDataRole.UserRole
SYNC_LAMP_COLORS = {
    "FREERUN": "#bf3f4a",
    "HOLDOVER": "#a56910",
    "LOCKED": "#238251",
}
STEP_NAMES = (
    "啟動", "正常", "PTP 降級｜範圍內", "PTP 降級｜範圍外",
    "PTP 與 SyncE 降級", "恢復正常", "SyncE 降級｜範圍內",
    "SyncE 降級｜範圍外", "恢復正常", "S-Plane 中斷",
)


class SyncTestPage(QWidget):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self.monitor = None
        self.context = None
        self.run_number = 0
        self.notification_id = ""
        self.detector = ConfStepDetector(synce=False)
        self.assessment = StepAssessment()
        self.assessed_at = ""
        self.timer = QTimer(self, interval=100)
        self.timer.timeout.connect(self.drain_updates)

        body = QVBoxLayout(self)
        body.setContentsMargins(9, 6, 9, 7)
        body.setSpacing(5)
        controls = QHBoxLayout()
        controls.setSpacing(7)
        self.start_button = QPushButton("開始監測")
        self.start_button.setObjectName("netconfButton")
        self.stop_button = QPushButton("停止監測")
        self.export_button = QPushButton("匯出監測 JSON")
        self.export_button.setToolTip(f"保留最近 {SAMPLE_LIMIT} 筆取樣與 {EVENT_LIMIT} 筆通知或訂閱紀錄。")
        self.mode = QComboBox()
        self.mode.addItems(["僅 PTP", "PTP + SyncE"])
        controls.addWidget(QLabel("O-RU G.8275.1  ·  LLS-C1 / C2 / C3"))
        controls.addSpacing(8)
        controls.addWidget(QLabel("測試模式"))
        controls.addWidget(self.mode)
        controls.addStretch(1)
        for button in (self.start_button, self.stop_button, self.export_button):
            controls.addWidget(button)
        body.addLayout(controls)

        self.poll_status = self.text_label("每秒取樣 · 請先建立 NETCONF 連線")
        self.notification_status = self.text_label("同步通知 · 尚未訂閱")
        status_row = QHBoxLayout()
        status_row.setSpacing(18)
        status_row.addWidget(self.poll_status, 1)
        status_row.addWidget(self.notification_status, 2)
        body.addLayout(status_row)

        comparison = QHBoxLayout()
        expected_box = QGroupBox("自動判讀 · CONF 3.3.2")
        expected_layout = QVBoxLayout(expected_box)
        lamps = QHBoxLayout()
        lamps.setSpacing(4)
        self.sync_lamps = {}
        self.lit_sync_state = None
        for state in SYNC_LAMP_COLORS:
            lamp = QLabel()
            lamp.setFixedSize(10, 10)
            caption = QLabel(state)
            self.sync_lamps[state] = (lamp, caption)
            lamps.addWidget(lamp, alignment=Qt.AlignmentFlag.AlignVCenter)
            lamps.addWidget(caption)
            lamps.addSpacing(9)
        lamps.addStretch(1)
        expected_layout.addLayout(lamps)
        self.show_sync_lamps("")
        self.step_summary = self.text_label()
        self.step_summary.setStyleSheet("font-weight: 600;")
        self.step_basis = self.text_label()
        self.expectation = self.text_label()
        expected_layout.addWidget(self.step_summary)
        expected_layout.addWidget(self.step_basis)
        expected_layout.addWidget(self.expectation)
        comparison.addWidget(expected_box, 4, Qt.AlignmentFlag.AlignTop)

        latest_box = QGroupBox("NETCONF 最近一次讀回")
        latest_layout = QVBoxLayout(latest_box)
        self.latest = self.text_label("尚未取樣")
        self.latest.setToolTip("依相符步驟的 PTP 來源狀態選取 clock-class 與對應埠號。")
        self.source_table = self.make_table(("來源", "local-port-number", "state", "clock-class / quality-level"))
        self.source_table.hide()
        latest_layout.addWidget(self.latest)
        latest_layout.addWidget(self.source_table)
        for layout in (expected_layout, latest_layout):
            layout.setContentsMargins(8, 4, 8, 4)
            layout.setSpacing(3)
            layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        comparison.addWidget(latest_box, 5, Qt.AlignmentFlag.AlignTop)
        body.addLayout(comparison)

        self.state_icons = {state: self.state_icon(color) for state, color in SYNC_LAMP_COLORS.items()}
        self.state_icons["UNLOCKED"] = self.state_icons["FREERUN"]
        self.samples = self.make_table((
            "PC 取樣時間", "自動判讀", "sync-state", "PTP lock", "PTP source",
            "PTP class¹", "SyncE lock", "SyncE source", "RPC",
        ))
        self.notifications = self.make_table(
            ("PC 收到時間", "最近判讀", "通知", "值", "DUT eventTime"))
        self.xml_table = self.samples
        for table in (self.samples, self.notifications):
            table.setIconSize(QSize(10, 10))

        self.samples.header().setStretchLastSection(False)
        sample_headers = self.samples.headerItem()
        sample_headers.setToolTip(3, "NETCONF ptp-status/lock-state")
        sample_headers.setToolTip(4, "NETCONF ptp-status/sources/state。若有採用 PTP 來源埠，與 PTP class¹ 顯示同一埠。滑鼠停留可查看各埠。")
        sample_headers.setToolTip(
            5, "PTP clock-class¹ 依預期的來源狀態取第一筆相符來源。若有 PTP 回報，但未找到相符來源或來源為 DISABLED，規格取值為 255。")
        sample_headers.setToolTip(6, "NETCONF synce-status/lock-state")
        sample_headers.setToolTip(7, "NETCONF synce-status/sources/state。滑鼠停留可查看各埠。")
        self.notifications.headerItem().setToolTip(1, "收到通知時，最近一次取樣的自動判讀。")
        header = self.notifications.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(3, self.notifications.fontMetrics().horizontalAdvance("UNLOCKED") + 28)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(4, 110)

        histories = QSplitter(Qt.Orientation.Horizontal)
        histories.addWidget(self.labeled_panel(QLabel("每秒取樣"), self.samples))
        histories.addWidget(self.labeled_panel(QLabel("同步通知"), self.notifications))
        histories.setChildrenCollapsible(False)
        histories.setStretchFactor(1, 1)
        histories.setSizes([675, 545])

        self.xml_caption = QLabel("NETCONF XML")
        self.xml = QPlainTextEdit(readOnly=True)
        self.xml.setPlaceholderText("選取左側取樣或右側通知，查看 NETCONF XML。")
        self.xml.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        evidence = QSplitter(Qt.Orientation.Vertical)
        evidence.addWidget(histories)
        evidence.addWidget(self.labeled_panel(self.xml_caption, self.xml))
        evidence.setStretchFactor(0, 3)
        evidence.setStretchFactor(1, 2)
        evidence.setChildrenCollapsible(False)
        evidence.setSizes([320, 145])
        body.addWidget(evidence, 1)

        self.start_button.clicked.connect(self.start)
        self.stop_button.clicked.connect(lambda: self.stop())
        self.export_button.clicked.connect(self.export)
        self.mode.currentIndexChanged.connect(self.update_mode)

        for table in (self.samples, self.notifications):
            table.currentItemChanged.connect(lambda *_args, view=table: self.select_evidence(view))
            table.itemClicked.connect(lambda *_args, view=table: self.select_evidence(view))
            table.itemActivated.connect(lambda *_args, view=table: self.select_evidence(view))
        self.update_mode()
        self.sync()

    @staticmethod
    def text_label(text=""):
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    @staticmethod
    def make_table(headers):
        table = QTreeWidget()
        table.setHeaderLabels(headers)
        table.setRootIsDecorated(False)
        table.setUniformRowHeights(True)
        table.setAlternatingRowColors(True)
        table.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        return table

    @staticmethod
    def labeled_panel(label, widget):
        label.setStyleSheet("font-weight: 600;")
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        layout.addWidget(label)
        layout.addWidget(widget, 1)
        return panel

    @staticmethod
    def state_icon(color):
        pixmap = QPixmap(20, 20)
        pixmap.setDevicePixelRatio(2)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(color))
        painter.drawEllipse(1, 1, 8, 8)
        painter.end()
        return QIcon(pixmap)

    @staticmethod
    def step_list(candidates):
        return "、".join(str(number) for number in candidates)

    def step_label(self):
        if self.assessment.inferred is not None:
            return f"{self.assessment.inferred}（推定）"
        return self.step_list(self.assessment.candidates) or "—"

    def update_mode(self, *_args):
        self.detector = ConfStepDetector(synce=self.mode.currentIndex() == 1)
        self.show_assessment(StepAssessment())
        if self.monitor is not None:
            self.clear_sample("等待此模式的 NETCONF 取樣")
            if self.monitor.running and not self.monitor.cancel.is_set():
                self.add_evidence(self.samples, "mode", stamp(), value=self.mode.currentText())

    def show_assessment(self, assessment, timestamp=""):
        self.assessment = assessment
        self.assessed_at = timestamp
        number = assessment.number
        candidates = self.step_list(assessment.candidates)
        self.step_basis.setText(assessment.message)
        if number is None:
            self.step_summary.setText(f"候選步驟 {candidates}" if candidates else "尚未判定步驟")
            self.expectation.clear()
            self.expectation.hide()
            return

        step = ConfStep(number, self.detector.synce)
        title = "推定" if assessment.inferred is not None else "符合"
        name = STEP_NAMES[number - 1]
        if not step.synce and number in (5, 7, 8):
            name = "PTP 降級｜維持範圍外" if number == 5 else "PTP 維持正常"
        self.step_summary.setText(f"{title}第 {number} 步 · {name}")
        if assessment.inferred is not None and len(assessment.candidates) > 1:
            self.step_basis.setText(f"{assessment.message}。相符步驟 {candidates}。")
        expected = step.expected
        stimulus = f"PTP {PTP_STIMULUS[number - 1]}"
        if step.synce:
            stimulus += f"  ·  SyncE {SYNCE_STIMULUS[number - 1]}"
        summary = (
            f"{stimulus}\n預期 sync-state  {expected.sync_state}"
            f"  ·  PTP lock-state  {expected.ptp_lock}  ·  source  {expected.ptp_state}"
            f"  ·  clock-class  {expected.clock_class}"
        )
        if step.synce:
            summary += (
                f"\nSyncE lock-state  {expected.synce_lock}  ·  source  {expected.synce_state}"
                f"  ·  quality-level  {expected.quality_level}"
            )
        self.expectation.setText(summary)
        self.expectation.show()

    def sync(self):
        connected = self.window.client.connected and not self.window.demo
        ongoing = self.monitor is not None and self.monitor.running
        self.start_button.setEnabled(bool(connected and not self.window.busy and not ongoing
                                          and not self.window._close_requested))
        self.stop_button.setEnabled(bool(ongoing and not self.monitor.cancel.is_set()))
        self.export_button.setEnabled(bool(self.samples.topLevelItemCount()
                                           or self.notifications.topLevelItemCount()))
        if self.monitor is None:
            hint = "已連線，按開始監測" if connected else "請先建立 NETCONF 連線"
            self.poll_status.setText("每秒取樣 · " + hint)

    def start(self):
        if not self.start_button.isEnabled():
            return
        context = self.window.client.context
        try:
            monitor = SyncMonitor(context)
        except Exception as exc:
            self.poll_status.setText("啟動失敗 · " + str(exc))
            return
        self.context = context
        self.monitor = monitor
        self.run_number += 1
        self.notification_id = ""
        self.update_mode()
        self.latest.setText("等待本次取樣")
        self.poll_status.setText(f"每秒取樣 · session {monitor.manager.session_id} · 等待回應")
        self.notification_status.setText("同步通知 · 建立獨立 NETCONF 訂閱中")
        self.add_evidence(self.samples, "start", stamp(), value="開始監測")
        monitor.start()
        self.timer.start()
        self.sync()

    def stop(self, reason="已停止"):
        if self.monitor is not None and not self.monitor.cancel.is_set():
            self.monitor.stop()
            self.drain_updates()
            self.poll_status.setText("每秒取樣 · " + reason)
            self.notification_status.setText("同步通知 · " + reason)
            self.add_evidence(self.samples, "stop", stamp(), value=reason)
        self.sync()

    def drain_updates(self):
        monitor = self.monitor
        if monitor is None:
            return
        if not monitor.cancel.is_set() and (
            self.window.client.context is not self.context or not monitor.manager.connected
        ):
            self.stop("主要 NETCONF 連線已中斷")
            return
        for _ in range(100):
            try:
                kind, timestamp, payload = monitor.updates.get_nowait()
            except Empty:
                if not monitor.running:
                    self.timer.stop()
                break
            if kind == "sample":
                status, xml, milliseconds = payload
                self.show_assessment(self.detector.observe(status), timestamp)
                reference = self.assessment.ptp_reference(status, self.detector.synce)
                self.show_sample(timestamp, status, reference)
                self.poll_status.setText(f"每秒取樣 · session {monitor.manager.session_id} · {milliseconds} ms")
                self.add_evidence(self.samples, kind, timestamp, xml=xml, status=status,
                                  elapsed_ms=milliseconds, ptp_reference_port=reference[0],
                                  ptp_reference_clock_class=reference[1])
            elif kind in {"poll_error", "poll_timeout"}:
                label = "已暫停，RPC 逾時" if kind == "poll_timeout" else "讀取失敗"
                message, xml = payload
                self.poll_status.setText("每秒取樣 · " + label + " · " + message)
                self.show_assessment(StepAssessment(message="本次取樣失敗 · 查看讀取紀錄"))
                self.clear_sample("本次取樣無資料 · 查看下方紀錄")
                self.add_evidence(self.samples, kind, timestamp, xml=xml, value=message)
            elif kind == "subscribed":
                self.notification_id = payload
                self.notification_status.setText(f"同步通知 · 已訂閱 NETCONF · session {payload}")
                self.add_evidence(self.notifications, kind, timestamp, value="已訂閱 NETCONF")
            elif kind in {"subscription_status", "subscription_error"}:
                self.notification_status.setText("同步通知 · " + payload)
                self.add_evidence(self.notifications, kind, timestamp, value=payload)
            elif kind == "notification":
                name, value, event_time, xml = payload
                self.add_evidence(self.notifications, kind, timestamp,
                                  xml=xml, name=name, value=value, event_time=event_time)
            elif kind == "notification_error":
                self.add_evidence(self.notifications, kind, timestamp, value=payload)
        self.sync()

    def show_sync_lamps(self, state):
        state = state.replace("-", "")
        if state == self.lit_sync_state:
            return
        self.lit_sync_state = state
        for name, (lamp, caption) in self.sync_lamps.items():
            lit = name == state
            color = SYNC_LAMP_COLORS[name] if lit else "#bbc5d0"
            lamp.setProperty("lit", lit)
            lamp.setStyleSheet(f"background-color: {color}; border-radius: 5px;")
            caption.setStyleSheet(f"color: {color if lit else '#546478'}; font-weight: {700 if lit else 400};")
            caption.setAccessibleName(f"{name} · {'點亮' if lit else '未點亮'}")

    def clear_sample(self, message):
        self.latest.setText(message)
        self.source_table.clear()
        self.source_table.hide()
        self.show_sync_lamps("")

    def show_sample(self, timestamp, status, reference):
        self.show_sync_lamps(status.sync_state)
        port, value = reference
        reference_text = f"{value}（port {port}）" if value and port else value
        self.latest.setText(
            f"{timestamp[11:23]}  ·  sync-state  {status.sync_state or '—'}"
            f"  ·  PTP clock-class¹  {reference_text or '—'}\n"
            f"PTP lock-state  {status.ptp_lock or '—'}  ·  SyncE lock-state  {status.synce_lock or '—'}"
        )
        self.source_table.clear()
        for protocol, rows in (("PTP", status.ptp_sources), ("SyncE", status.synce_sources)):
            for row in rows:
                value = row.value or "—"
                if protocol == "SyncE" and row.ssm:
                    value += f" ({row.ssm})"
                self.source_table.addTopLevelItem(QTreeWidgetItem([protocol, row.port, row.state, value]))
        visible_rows = min(self.source_table.topLevelItemCount(), 3)
        if visible_rows:
            height = self.source_table.header().sizeHint().height() + 2 * self.source_table.frameWidth()
            height += visible_rows * self.source_table.sizeHintForRow(0)
            self.source_table.setFixedHeight(height)
        self.source_table.setVisible(bool(visible_rows))

    @staticmethod
    def source_state(sources: tuple[Source, ...], reference_port: str = "") -> tuple[str, str]:
        reference = next((source for source in sources if reference_port and source.port == reference_port), None)
        states = {source.state for source in sources if source.state}
        if reference is not None:
            value = reference.state or "—"
        elif len(states) > 1:
            value = "多種狀態"
        else:
            value = next(iter(states), "—")

        ports = [
            f"port {source.port or '—'} · {source.state or '—'}"
            + (" · PTP class¹ 採用" if source is reference else "")
            for source in sources
        ]
        return value, "\n".join(ports) or "NETCONF 未回報來源。"

    def add_evidence(self, table, kind, timestamp, *, xml="", **details):
        is_sample = table is self.samples
        entry = {
            "run": self.run_number,
            "session_id": str(self.monitor.manager.session_id),
            "observed_at": timestamp,
            "step": self.assessment.number,
            "candidate_steps": list(self.assessment.candidates),
            "step_inferred": self.assessment.inferred is not None,
            "step_basis": self.assessment.message,
            "step_read_at": self.assessed_at,
            "test_synce": self.detector.synce,
            "kind": kind,
            **details,
        }
        label = self.step_label()
        time_text = timestamp[11:23]
        if kind == "sample":
            status = details["status"]
            clock = details["ptp_reference_clock_class"]
            ptp_source, ptp_tooltip = self.source_state(status.ptp_sources, details["ptp_reference_port"])
            synce_source, synce_tooltip = self.source_state(status.synce_sources)
            entry["status"] = asdict(status)
            cells = [time_text, label, status.sync_state or "—", status.ptp_lock or "—",
                     ptp_source, clock or "—", status.synce_lock or "—", synce_source,
                     f"{details['elapsed_ms']} ms"]
        elif is_sample:
            marker = {"start": "開始", "stop": "停止", "mode": "切換模式"}.get(kind, "讀取失敗")
            cells = [time_text, label, marker]
        else:
            entry["subscription_session_id"] = self.notification_id
            event_time = details.get("event_time", "")
            device_clock = event_time.partition("T")[2] or event_time
            cells = [time_text, label, details.get("name", "訂閱"), details["value"], device_clock]
        if xml:
            entry["xml"] = xml
        selected = table.currentItem()
        follow = selected is table.topLevelItem(0)
        row = QTreeWidgetItem(cells)
        row.setData(0, VALUE_ROLE, entry)
        row.setToolTip(0, timestamp)
        if kind == "sample":
            row.setToolTip(4, ptp_tooltip)
            row.setToolTip(7, synce_tooltip)
        elif not is_sample:
            row.setToolTip(2, cells[2])
            row.setToolTip(3, cells[3])
            row.setToolTip(4, event_time)

        columns = {"sample": (2, 3, 6), "notification": (3,)}.get(kind, ())
        for column in columns:
            icon = self.state_icons.get(cells[column].replace("-", ""))
            if icon is not None:
                row.setIcon(column, icon)

        # Keep each table's selected row without redirecting the shared XML
        # preview when a new sample or notification arrives in the other table.
        with QSignalBlocker(table):
            table.insertTopLevelItem(0, row)
            limit = SAMPLE_LIMIT if is_sample else EVENT_LIMIT
            if table.topLevelItemCount() > limit:
                table.takeTopLevelItem(limit)
            if follow or table.currentItem() is None:
                table.setCurrentItem(row)
        if table is self.xml_table and table.currentItem() is not selected:
            self.update_xml()

    def select_evidence(self, table):
        self.xml_table = table
        self.update_xml()

    def update_xml(self):
        row = self.xml_table.currentItem()
        entry = row.data(0, VALUE_ROLE) if row else {}
        source = "每秒取樣" if self.xml_table is self.samples else "同步通知"
        timestamp = entry.get("observed_at", "")[11:23]
        self.xml_caption.setText(f"NETCONF XML · {source} · {timestamp}" if timestamp else "NETCONF XML")
        self.xml.setPlainText(raw_rpc.pretty_xml(entry.get("xml", entry.get("value", ""))))

    def export(self):
        path, _ = QFileDialog.getSaveFileName(self, "匯出監測 JSON", "conf-3.3.2.json", "JSON (*.json)")
        if not path:
            return
        result = {"test": "O-RAN WG4 CONF v11.00 §3.3.2", "exported_at": stamp()}
        for name, table in (("samples", self.samples), ("notifications", self.notifications)):
            result[name] = [table.topLevelItem(i).data(0, VALUE_ROLE)
                            for i in reversed(range(table.topLevelItemCount()))]
        try:
            Path(path).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            self.window.show_error(exc)
