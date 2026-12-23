from __future__ import annotations

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from app.config import DEFAULT_GROUP, VENDOR_PORTS, DeviceConfig
from app.device_manager import DeviceManager
from app.hcnetsdk import stream_key_bytes
from app.ui.icons import app_icon, icon


def device_management_url(host: str, web_url: str = "") -> QUrl:
    if web_url.strip():
        url = QUrl(web_url.strip(), QUrl.ParsingMode.StrictMode)
    else:
        url = QUrl()
        url.setScheme("http")
        url.setHost(host.strip())
    if (
        url.isValid() and url.scheme() in ("http", "https") and url.host()
        and "@" not in url.authority()
    ):
        return url
    return QUrl()


class _TestWorker(QObject):
    finished = Signal(bool, str)


class DeviceDialog(QDialog):
    """Modal dialog for adding or editing an NVR / IPC device."""

    def __init__(
        self, device_manager: DeviceManager, device: DeviceConfig | None = None, parent=None,
        *, groups: tuple[str, ...] | list[str] = (), selected_group: str | None = None,
        default_group: str = DEFAULT_GROUP, existing_devices: tuple[DeviceConfig, ...] = (),
    ):
        super().__init__(parent)
        self.device_manager = device_manager
        self._editing = device
        self._existing_devices = tuple(existing_devices)
        self.default_group = default_group
        self.setWindowTitle("编辑设备" if device else "添加录像机 / 摄像头")
        self.setWindowIcon(app_icon())
        self.setMinimumWidth(440)
        self._build_ui(device, groups, selected_group or default_group)

    def _build_ui(
        self, dev: DeviceConfig | None, groups: tuple[str, ...] | list[str], selected_group: str,
    ) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(12)

        self.form = form = QFormLayout()
        form.setSpacing(10)

        self.name_edit = QLineEdit(dev.name if dev else "")
        self.name_edit.setPlaceholderText("例如：办公区 NVR / 大门摄像头")

        group = (dev.group or self.default_group) if dev else selected_group
        self.group_combo = QComboBox()
        self.group_combo.setEditable(True)
        self.group_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.group_combo.addItems(list(dict.fromkeys((*groups, self.default_group, group))))
        self.group_combo.setCurrentText(group)
        self.group_combo.lineEdit().setPlaceholderText("选择已有分组或输入新分组")

        self.host_edit = QLineEdit(dev.host if dev else "")
        self.host_edit.setPlaceholderText("例如：192.168.1.64 或域名")

        self.web_url_edit = QLineEdit(dev.web_url if dev else "")
        self.web_url_edit.setPlaceholderText("留空使用设备地址，例如 https://192.168.1.64:8443")

        self.vendor_combo = QComboBox()
        self.vendor_combo.addItem("海康威视", "hikvision")
        self.vendor_combo.addItem("大华", "dahua")
        self._vendor = dev.vendor if dev else "hikvision"
        self.vendor_combo.setCurrentIndex(self.vendor_combo.findData(self._vendor))
        self.vendor_combo.currentIndexChanged.connect(self._on_vendor_changed)

        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(dev.port if dev else VENDOR_PORTS[self._vendor])

        self.user_edit = QLineEdit(dev.username if dev else "admin")

        pwd_row = QHBoxLayout()
        pwd_row.setContentsMargins(0, 0, 0, 0)
        self.pwd_edit = QLineEdit()
        self.pwd_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.toggle_pwd_btn = QPushButton(icon("eye"), "显示")
        self.toggle_pwd_btn.setFixedWidth(56)
        self.toggle_pwd_btn.setCheckable(True)
        self.toggle_pwd_btn.toggled.connect(self._on_toggle_pwd)
        if dev:
            self.toggle_pwd_btn.hide()
            self.pwd_edit.setPlaceholderText("留空保留原密码，修改连接地址或账号需重新填写")
        pwd_row.addWidget(self.pwd_edit, 1)
        pwd_row.addWidget(self.toggle_pwd_btn)

        self.remark_edit = QLineEdit(dev.remark if dev else "")
        self.remark_edit.setPlaceholderText("可选备注")

        self.enabled_chk = QCheckBox("启用该设备（启动或一键连接时自动登录）")
        self.enabled_chk.setChecked(dev.enabled if dev else True)

        form.addRow("设备名称:", self.name_edit)
        form.addRow("所属分组:", self.group_combo)
        form.addRow("设备品牌", self.vendor_combo)
        self.kind = QComboBox()
        for key, text in (("auto", "自动识别"), ("camera", "单通道摄像头"), ("recorder", "录像机")):
            self.kind.addItem(text, key)
        self.kind.setCurrentIndex(self.kind.findData(dev.device_kind if dev else "auto"))
        form.addRow("列表类型", self.kind)
        form.addRow("IP / 地址*:", self.host_edit)
        form.addRow("SDK 端口*:", self.port_spin)
        form.addRow("网页管理地址", self.web_url_edit)
        form.addRow("用户名*:", self.user_edit)
        form.addRow("新密码:" if dev else "密码*:", pwd_row)
        self.key_edit = QLineEdit(dev.stream_key if dev else "")
        self.key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_edit.setPlaceholderText("可选，6 位验证码或 16 字节密钥")
        self.key_edit.setToolTip("填写海康「安全服务 → 加密密钥」中的原值，区分大小写。若与萤石云验证码同步，直接填 6 位，无需补零。清空后保存可移除密钥。")
        form.addRow("码流解密密钥", self.key_edit)
        form.addRow("备注:", self.remark_edit)
        form.addRow("", self.enabled_chk)

        root.addLayout(form)

        self.test_status_label = QLabel()
        self._update_vendor_hint()
        self.test_status_label.setProperty("muted", True)
        self.test_status_label.setWordWrap(True)
        root.addWidget(self.test_status_label)

        btn_row = QHBoxLayout()
        self.test_btn = QPushButton(icon("api"), "测试连接")
        self.test_btn.clicked.connect(self._on_test_connection)
        self.cancel_btn = QPushButton(icon("close"), "取消")
        self.cancel_btn.clicked.connect(self.reject)
        self.save_btn = QPushButton(icon("save"), "保存")
        self.save_btn.setProperty("accent", True)
        self.save_btn.clicked.connect(self._on_save)

        btn_row.addWidget(self.test_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(self.cancel_btn)
        btn_row.addWidget(self.save_btn)
        root.addLayout(btn_row)

    def _on_vendor_changed(self) -> None:
        next_vendor = self.vendor_combo.currentData()
        if self.port_spin.value() == VENDOR_PORTS[self._vendor]:
            self.port_spin.setValue(VENDOR_PORTS[next_vendor])
        self._vendor = next_vendor
        self._update_vendor_hint()

    def _update_vendor_hint(self) -> None:
        self.form.setRowVisible(self.key_edit, self._vendor == "hikvision")
        self.test_status_label.setText(f"{self.vendor_combo.currentText()}默认服务端口 {VENDOR_PORTS[self._vendor]}")

    def _on_toggle_pwd(self, checked: bool) -> None:
        self.pwd_edit.setEchoMode(QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password)
        self.toggle_pwd_btn.setText("隐藏" if checked else "显示")
        self.toggle_pwd_btn.setIcon(icon("eye-invisible" if checked else "eye"))

    def _password(self) -> str:
        entered = self.pwd_edit.text()
        old = self._editing
        if entered or not old:
            return entered
        if (self._vendor == old.vendor and self.host_edit.text().strip().lower() == old.host.lower()
                and self.port_spin.value() == old.port and self.user_edit.text().strip() == old.username):
            return old.password
        return ""

    def _validate(self) -> tuple[bool, str]:
        if not self.host_edit.text().strip():
            return False, "请填写设备 IP 或域名。"
        if not self.user_edit.text().strip():
            return False, "请填写登录用户名。"
        if not self._password():
            return False, "请填写登录密码。"
        try:
            stream_key_bytes(self._stream_key(), self._vendor)
        except ValueError as exc:
            return False, str(exc)
        return True, ""

    def _stream_key(self):
        return self.key_edit.text() if self._vendor == "hikvision" else ""

    def _on_test_connection(self) -> None:
        ok, err = self._validate()
        if not ok:
            QMessageBox.warning(self, "参数不完整", err)
            return

        host = self.host_edit.text().strip()
        port = self.port_spin.value()
        user = self.user_edit.text().strip()
        pwd = self._password()
        vendor = self._vendor
        key = self._stream_key()

        self.test_btn.setEnabled(False)
        self.test_status_label.setStyleSheet("color: #d29922;")
        self.test_status_label.setText(f"正在连接 {host}:{port}，请稍候...")

        worker = _TestWorker()
        worker.finished.connect(self._test_finished)
        manager = self.device_manager

        def _run() -> None:
            try:
                res = manager.test_connection(host, port, user, pwd, vendor, key)
                online_cnt = sum(1 for c in res.channels if c.online)
                msg = (
                    f"连接成功！序列号：{res.serial_number or '未知'}，"
                    f"共识别 {len(res.channels)} 路通道（在线 {online_cnt} 路）。"
                )
                if key:
                    msg += " SDK 已接受密钥，尚未验证解密出画。"
                worker.finished.emit(True, msg)
            except Exception as exc:
                worker.finished.emit(False, f"连接失败：{exc}")

        manager.submit_connection_test(_run)

    def _test_finished(self, success: bool, msg: str) -> None:
        self.test_btn.setEnabled(True)
        color = "#3fb950" if success else "#f85149"
        self.test_status_label.setStyleSheet(f"color: {color};")
        self.test_status_label.setText(msg)

    def _duplicate_device(self) -> DeviceConfig | None:
        host = self.host_edit.text().strip().casefold()
        port = self.port_spin.value()
        for other in self._existing_devices:
            if self._editing is not None and other.id == self._editing.id:
                continue
            if other.endpoint == (self._vendor, host, port):
                return other
        return None

    def _on_save(self) -> None:
        ok, err = self._validate()
        if not ok:
            QMessageBox.warning(self, "参数不完整", err)
            return
        duplicate = self._duplicate_device()
        if duplicate is not None:
            QMessageBox.warning(
                self, "设备已存在",
                f"已添加过相同的录像机：{duplicate.name}（{duplicate.host}:{duplicate.port}）。\n"
                "如需修改，请在设备列表中编辑该设备。",
            )
            return
        if self.web_url_edit.text().strip() and device_management_url("", self.web_url_edit.text()).isEmpty():
            QMessageBox.warning(self, "网页管理地址无效", "请输入完整的 HTTP 或 HTTPS 地址，地址中请勿包含用户名或密码。")
            return
        self.accept()

    def build_config(self) -> DeviceConfig:
        base_id = self._editing.id if self._editing else None
        cfg = DeviceConfig(
            vendor=self._vendor, device_kind=self.kind.currentData(),
            name=self.name_edit.text().strip(),
            host=self.host_edit.text().strip(),
            web_url=self.web_url_edit.text().strip(),
            port=self.port_spin.value(),
            username=self.user_edit.text().strip(),
            password=self._password(), stream_key=self._stream_key(),
            group=self.group_combo.currentText().strip() or self.default_group,
            enabled=self.enabled_chk.isChecked(),
            remark=self.remark_edit.text().strip(),
        )
        if self._editing:
            cfg.id = base_id
            cfg.channel_remarks = self._editing.channel_remarks.copy()
            cfg.channel_order = self._editing.channel_order
            cfg.hidden_channels = self._editing.hidden_channels
        if not cfg.name:
            cfg.name = cfg.display_name
        return cfg
