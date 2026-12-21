"""Listening channel and per-port volume controls."""
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton,
                               QSlider, QVBoxLayout)

class AudioDialog(QDialog):
    def __init__(self, parent, sdk, channels, log, listening, listen=None):
        super().__init__(parent)
        self.sdk, self.channels, self.log, self.listen = sdk, channels, log, listen
        self.listening = listening
        self.setWindowTitle("回放音频" if listen else "预览音频")
        self.setMinimumWidth(410)
        self.setModal(True)
        self.worker = ThreadPoolExecutor(1, thread_name_prefix="audio-volume")
        self.pending = None
        self.poll = QTimer(self, interval=100)
        self.poll.timeout.connect(self._poll)
        layout = QVBoxLayout(self)
        self.source = QComboBox()
        self.source.currentIndexChanged.connect(self._select)
        layout.addWidget(self.source)
        self.state = QLabel()
        layout.addWidget(self.state)
        if listen:
            self.listen_button = QPushButton("监听此路")
            self.listen_button.clicked.connect(self._listen)
            layout.addWidget(self.listen_button)
        row = QHBoxLayout()
        row.addWidget(QLabel("当前通道音量"))
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 100)
        self.slider.setTracking(False)
        self.value = QLabel()
        self.slider.valueChanged.connect(self._volume)
        self.slider.sliderMoved.connect(lambda n: self.value.setText(f"{n}%"))
        row.addWidget(self.slider)
        row.addWidget(self.value)
        layout.addLayout(row)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.hide()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        close = QPushButton("关闭")
        close.clicked.connect(self.reject)
        layout.addWidget(close)

    def present(self, preferred):
        self.source.clear()
        for handle, name in self.channels().items():
            self.source.addItem(name, handle)
        self.source.setCurrentIndex(max(0, self.source.findData(preferred)))
        self._select()
        self.poll.start()
        self.open()

    def _select(self):
        handle = self.source.currentData()
        volume = self.sdk.audio_volume(handle) if handle is not None and hasattr(self.sdk, "audio_volume") else 100
        self.slider.blockSignals(True)
        self.slider.setValue(volume)
        self.slider.blockSignals(False)
        self.value.setText(f"{volume}%")
        self.status.hide()
        self._poll()

    def _listen(self):
        handle = self.source.currentData()
        if handle in self.channels():
            self.listen(handle)
            self.accept()

    def _volume(self, value):
        handle = self.source.currentData()
        if handle in self.channels() and not self.pending:
            self.value.setText(f"{value}%")
            self.pending = self.worker.submit(self.sdk.set_audio_volume, handle, value)
            self._poll()

    def _poll(self):
        handle = self.source.currentData()
        valid = handle in self.channels()
        active = valid and self.listening(handle)
        self.state.setText(("当前通道已请求播放声音" if active else "当前通道未开声")
                           if valid else "通道未播放或已切换，请重新打开音频面板。")
        if self.pending and self.pending.done():
            future, self.pending = self.pending, None
            try:
                future.result()
            except Exception as exc:
                self.log.emit("WARN", f"音频操作失败：{exc}")
                self._select()
                self.status.setText(str(exc))
                self.status.show()
            else:
                self.status.hide()
        self.source.setEnabled(not self.pending)
        self.slider.setEnabled(valid and not self.pending)
        if self.listen:
            self.listen_button.setEnabled(valid and not self.pending)

    def done(self, result):
        self.poll.stop()
        self.pending = None
        super().done(result)

    def shutdown(self):
        self.reject()
        self.worker.shutdown(wait=True, cancel_futures=True)
