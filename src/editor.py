import json
import subprocess
import imageio_ffmpeg
from pathlib import Path

from PySide6.QtCore import Qt, QUrl, QRect, QTimer
from PySide6.QtGui import QPixmap, QPainter, QColor, QPen
from PySide6.QtWidgets import (QDialog, QWidget, QLabel, QVBoxLayout, QHBoxLayout,
    QGridLayout, QFormLayout, QComboBox, QSpinBox, QDoubleSpinBox, QPushButton,
    QLineEdit, QCheckBox, QSlider, QMessageBox, QMenu, QFileDialog, QDialogButtonBox,
    QStyle, QStyleOptionSlider)

from engine import VIDEO, FLAGS
from i18n import tr, settings
from media_edit import probe
from quick_convert import QuickConvert


def row(*items):
    layout = QHBoxLayout()
    for item in items:
        layout.addWidget(item)
    return layout


def button(text, action):
    widget = QPushButton(text)
    widget.setAutoDefault(False)
    widget.clicked.connect(action)
    return widget


def number(value, low, high, decimals=False):
    box = QDoubleSpinBox() if decimals else QSpinBox()
    if decimals:
        box.setDecimals(3)
    box.setRange(low, high)
    box.setValue(value)
    return box


def combo(values):
    box = QComboBox()
    box.addItems(values)
    return box


class Timeline(QSlider):
    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return super().mousePressEvent(event)
        self.setSliderDown(True)
        self.seek_at(event)

    def mouseMoveEvent(self, event):
        if self.isSliderDown():
            self.seek_at(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.seek_at(event)
            self.setSliderDown(False)

    def seek_at(self, event):
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        handle = self.style().subControlRect(QStyle.CC_Slider, option, QStyle.SC_SliderHandle, self)
        span = max(1, self.width() - handle.width())
        offset = round(event.position().x() - handle.width()/2)
        self.setSliderPosition(QStyle.sliderValueFromPosition(
            self.minimum(), self.maximum(), offset, span, option.upsideDown))


class Preview(QWidget):
    def __init__(self, editor):
        super().__init__()
        self.editor = editor
        self.frame = QPixmap()
        self.anchor = None
        self.setMouseTracking(True)
        self.setMinimumSize(400, 250)
        self.setCursor(Qt.CrossCursor)

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor('#172033'))
        w, h = self.editor.original
        self.scale = min(self.width()/w, self.height()/h)
        p.translate((self.width()-w*self.scale)/2, (self.height()-h*self.scale)/2)
        p.scale(self.scale, self.scale)
        self.transform = p.transform()
        p.drawPixmap(QRect(0, 0, w, h), self.frame)
        region = QRect(*self.editor.crop())
        p.setPen(QPen(QColor('#68cfff'), 2/self.scale))
        p.drawRect(region)
        p.setClipRegion(self.editor_mask(w, h, region))
        p.fillRect(QRect(0, 0, w, h), QColor(0, 0, 0, 145))
        p.setClipping(False)
        p.resetTransform()
        for _, handle in self.handles():
            p.fillRect(handle, QColor('#68cfff'))

    def handles(self):
        x, y, w, h = self.editor.crop()
        if (w, h) == self.editor.original:
            return
        rect = self.transform.mapRect(QRect(x, y, w, h))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                if not (dx or dy):
                    continue
                if (not dx and rect.width() < 30) or (not dy and rect.height() < 30):
                    continue
                cx = rect.x() + (dx+1)*rect.width()//2
                cy = rect.y() + (dy+1)*rect.height()//2
                yield (dx, dy), QRect(cx-4, cy-4, 9, 9)

    def hit(self, pos):
        for direction, handle in self.handles():
            if handle.adjusted(-3,-3,3,3).contains(pos):
                return direction
        rect = QRect(*self.editor.crop())
        if rect.size().toTuple() != self.editor.original and self.transform.mapRect(rect).contains(pos):
            return (0, 0)
        return None

    def editor_mask(self, w, h, region):
        from PySide6.QtGui import QRegion
        return QRegion(0, 0, w, h).subtracted(QRegion(region))

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        point = self.transform.inverted()[0].map(event.position()).toPoint()
        self.drag = self.hit(event.position().toPoint())
        if self.drag is not None or QRect(0, 0, *self.editor.original).contains(point):
            self.initial = self.editor.crop()
            self.anchor = point
            if self.editor.player and self.editor.player.isPlaying():
                self.editor.player.pause()

    def mouseMoveEvent(self, event):
        if self.anchor is None:
            direction = self.hit(event.position().toPoint())
            cursors = {None: Qt.CrossCursor, (0,0): Qt.SizeAllCursor,
                       (1,0): Qt.SizeHorCursor, (-1,0): Qt.SizeHorCursor,
                       (0,1): Qt.SizeVerCursor, (0,-1): Qt.SizeVerCursor,
                       (1,1): Qt.SizeFDiagCursor, (-1,-1): Qt.SizeFDiagCursor}
            self.setCursor(cursors.get(direction, Qt.SizeBDiagCursor))
            return
        point = self.transform.inverted()[0].map(event.position()).toPoint()
        if self.drag is not None:
            self.adjust_crop(point - self.anchor)
            return
        x, right = sorted((self.anchor.x(), point.x()))
        y, bottom = sorted((self.anchor.y(), point.y()))
        rect = QRect(x, y, right-x, bottom-y).intersected(QRect(0, 0, *self.editor.original))
        if not rect.isEmpty():
            self.editor.set_crop(*rect.getRect())

    def adjust_crop(self, delta):
        x, y, w, h = self.initial
        width, height = self.editor.original
        dx, dy = self.drag
        if not dx and not dy:
            x = max(0, min(width-w, x+delta.x()))
            y = max(0, min(height-h, y+delta.y()))
            self.editor.set_crop(x, y, w, h, constrain=False)
            return
        right, bottom = x+w, y+h
        max_w = right if dx < 0 else width-x
        max_h = bottom if dy < 0 else height-y
        w = max(1, min(max_w, w+dx*delta.x()))
        h = max(1, min(max_h, h+dy*delta.y()))
        if self.editor.ratio.currentIndex():
            a, b = map(int, self.editor.ratio.currentText().split(':'))
            factor = min(w/a if dx else max_w/a, h/b if dy else max_h/b)
            w, h = max(1, round(a*factor)), max(1, round(b*factor))
        self.editor.set_crop(right-w if dx < 0 else x, bottom-h if dy < 0 else y,
                             w, h, constrain=False)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.mouseMoveEvent(event)
            self.anchor = None


class Editor(QDialog):
    def __init__(self, path, worker):
        super().__init__()
        self.path, self.worker = path, worker
        self.original, self.seconds, audio, fps = probe(path)
        self.ext = path.suffix[1:].lower()
        self.folder = path.parent
        self.setWindowTitle('Simple File Converter · ' + tr('추가 변환'))
        self.setModal(True)
        self.setStyleSheet('''
            QPushButton:checked {background:#dce7ff;color:#254cb9;border-color:#6289ee}
            QPushButton {padding:4px 9px}
            QPushButton#primary {padding:6px 18px}
            QPushButton#anchor {padding:0; border-radius:3px}
            QComboBox {padding:4px 6px}
            QAbstractSpinBox {padding:3px;background:white;color:#20283b}
        ''')
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)
        self.simple = button(tr('심플'), lambda: self.mode(False))
        self.advanced = button(tr('고급'), lambda: self.mode(True))
        for b in (self.simple, self.advanced):
            b.setCheckable(True)
            b.setMinimumWidth(84)
        modes = row(self.simple, self.advanced)
        modes.addStretch()
        root.addLayout(modes)
        self.thumb = QLabel()
        self.thumb.setFixedSize(68, 52)
        w, h = self.original
        info = QLabel(f'{path.name[:36]}\n{w} × {h}   ·   {path.stat().st_size/1e6:.3f} MB')
        info.setTextFormat(Qt.PlainText)
        info.setWordWrap(True)
        if self.seconds:
            info.setText(info.text() + f'   ·   {fps:g} FPS   ·   {self.seconds:g} s')
        root.addLayout(row(self.thumb, info))
        body = QHBoxLayout()
        root.addLayout(body)
        self.left = QWidget()
        panel = QVBoxLayout(self.left)
        self.preview = Preview(self)
        panel.addWidget(self.preview, 1)
        body.addWidget(self.left, 1)
        self.player = None
        self.start = number(0, 0, self.seconds, True)
        self.end = number(self.seconds, 0, self.seconds, True)
        if self.seconds:
            from PySide6.QtMultimedia import QMediaPlayer, QVideoSink
            self.player = QMediaPlayer(self)
            self.sink = QVideoSink(self)
            self.player.setVideoSink(self.sink)
            self.sink.videoFrameChanged.connect(self.frame, Qt.QueuedConnection)
            self.seek = Timeline(Qt.Horizontal)
            self.seek.setRange(0, round(self.seconds*1000))
            self.seek.sliderMoved.connect(self.player.setPosition)
            self.player.positionChanged.connect(self.position, Qt.QueuedConnection)
            pix = QPixmap()
            result = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-v', 'error', '-i', str(path),
                                     '-frames:v','1','-f','image2pipe','-vcodec','png','-'],
                                    creationflags=FLAGS, capture_output=True, timeout=20)
            pix.loadFromData(result.stdout)
            self.image(pix)
            self.player.setSource(QUrl.fromLocalFile(str(path)))
            self.play_button = button('▶', self.play)
            self.player.playingChanged.connect(self.update_play_button)
            panel.addLayout(row(self.play_button, self.seek))
            times = row(QLabel('▶ s'), self.start, QLabel('■ s'), self.end)
            times.addStretch()
            panel.addLayout(times)
        else:
            self.image(QPixmap(str(path)))
        self.coords = [number(v, m, high) for v,m,high in zip((0,0,w,h),(0,0,1,1),(w-1,h-1,w,h))]
        self.ratio = combo(['↔', '1:1','4:3','16:9','9:16','4:5','21:9'])
        crop = QHBoxLayout()
        tools = QVBoxLayout()
        tools.addWidget(QLabel(tr('크롭')))
        tools.addLayout(row(self.ratio, button('↺', self.full)))
        crop.addLayout(tools)
        coordinates = QGridLayout()
        for i, (name, field) in enumerate(zip('XYWH', self.coords)):
            label = QLabel(name)
            label.setBuddy(field)
            field.setAccessibleName(name)
            coordinates.addWidget(label, i//2, (i%2)*2, Qt.AlignRight)
            coordinates.addWidget(field, i//2, (i%2)*2+1)
        crop.addSpacing(10)
        crop.addLayout(coordinates)
        anchors = QGridLayout()
        anchors.setSpacing(2)
        for i, symbol in enumerate('↖↑↗←•→↙↓↘'):
            target = button(symbol, lambda checked=False, index=i: self.align_crop(index))
            target.setObjectName('anchor')
            target.setFixedSize(22,22)
            anchors.addWidget(target, i//3, i%3)
        crop.addSpacing(10)
        crop.addLayout(anchors)
        crop.addStretch()
        panel.addLayout(crop)
        right = QVBoxLayout()
        body.addLayout(right)
        self.res = combo([tr('원본 유지')])
        for n in (2160,1440,1080,720,480,360):
            if self.seconds and n < min(w,h):
                self.res.addItem(f'{n}p', n)
        self.res.addItems(['75%', '50%', '25%', tr('직접 입력')])
        right.addWidget(QLabel(tr('해상도')))
        right.addWidget(self.res)
        self.custom = QWidget()
        self.width_box, self.height_box = number(w,1,32768), number(h,1,32768)
        self.lock = QCheckBox('🔗')
        self.lock.setChecked(True)
        self.custom.setLayout(row(self.width_box, QLabel('×'), self.height_box, self.lock))
        right.addWidget(self.custom)
        self.amount = number(0,0,999999,True)
        self.amount.setSpecialValueText('∞')
        self.unit = combo(['KB','MB','GB'])
        self.unit.setCurrentIndex(1)
        self.limit_label = QLabel(tr('목표 용량'))
        self.limit_row = row(self.limit_label, self.amount, self.unit)
        right.addLayout(self.limit_row)
        self.grid = QGridLayout()
        right.addLayout(self.grid)
        self.defaults = {tr('디스코드'):10,tr('카카오톡'):300,tr('이메일'):25}
        self.presets = json.loads(settings().value('sizePresets', json.dumps(self.defaults)))
        self.selected = None
        self.buttons()
        self.extra = QWidget()
        form = QFormLayout(self.extra)
        formats = VIDEO + ['gif'] if self.seconds else ['jpg','png','webp','bmp','tiff','gif']
        self.fmt = combo(list(dict.fromkeys([self.ext]+formats)))
        self.quality = number(85,1,100)
        self.fps = number(0,0,240,True)
        self.fps.setSpecialValueText(tr('원본 유지'))
        self.colors = number(256,4,256)
        self.audio = QCheckBox(tr('오디오 유지'))
        self.audio.setChecked(audio)
        self.alpha = QCheckBox(tr('투명도'))
        self.alpha.setChecked(True)
        form.addRow(tr('파일 형식'), self.fmt)
        form.addRow(tr('화질')+' %', self.quality)
        if self.seconds:
            form.addRow('FPS', self.fps)
        form.addRow(tr('색상 수'), self.colors)
        form.addRow(self.alpha)
        form.addRow(self.audio)
        self.output = button('', self.choose)
        self.update_folder()
        form.addRow(tr('저장 위치'), self.output)
        self.form, self.has_audio = form, audio
        right.addWidget(self.extra)
        right.addStretch()
        self.summary = QLabel()
        right.addWidget(self.summary)
        self.submit = button(tr('수정'), self.run)
        self.submit.setObjectName('primary')
        self.reset = button(tr('초기화'), self.restore)
        actions = row(button(tr('취소'), self.reject), self.reset, self.submit)
        actions.insertStretch(0)
        root.addLayout(actions)
        self.amount.valueChanged.connect(self.manual)
        self.unit.currentIndexChanged.connect(self.manual)
        self.width_box.valueChanged.connect(lambda: self.link(True))
        self.height_box.valueChanged.connect(lambda: self.link(False))
        self.ratio.activated.connect(self.full)
        for box in self.findChildren(QComboBox):
            box.currentIndexChanged.connect(self.refresh)
        for box in self.findChildren(QSpinBox) + self.findChildren(QDoubleSpinBox):
            box.valueChanged.connect(self.refresh)
        for box in self.findChildren(QCheckBox):
            box.toggled.connect(self.refresh)
        self.mode(False)

    def frame(self, frame):
        if frame.isValid():
            self.image(QPixmap.fromImage(frame.toImage()))

    def image(self, pix):
        self.preview.frame = pix
        self.preview.update()
        self.thumb.setPixmap(pix.scaled(self.thumb.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def update_play_button(self, playing):
        self.play_button.setText('■' if playing else '▶')

    def play(self):
        if self.player.isPlaying():
            self.player.pause()
        else:
            if not self.start.value() <= self.player.position()/1000 < self.end.value():
                self.player.setPosition(round(self.start.value()*1000))
            self.player.play()

    def position(self, ms):
        if not self.seek.isSliderDown():
            self.seek.setValue(ms)
        if ms >= self.end.value()*1000:
            self.player.pause()

    def choose(self):
        folder = QFileDialog.getExistingDirectory(self, dir=str(self.folder))
        if folder:
            self.folder = Path(folder)
            self.update_folder()

    def update_folder(self):
        name = self.folder.name or str(self.folder)
        self.output.setText('📁 ' + self.output.fontMetrics().elidedText(name, Qt.ElideMiddle, 140))
        self.output.setToolTip(str(self.folder))

    def buttons(self):
        while self.grid.count():
            self.grid.takeAt(0).widget().deleteLater()
        for i, name in enumerate([*self.presets, None]):
            b = button(name or '＋', lambda _, n=name: self.select(n))
            if name:
                b.setCheckable(True)
                b.setToolTip(f'{self.presets[name]:g} MB')
            b.setContextMenuPolicy(Qt.CustomContextMenu)
            b.customContextMenuRequested.connect(lambda pos,n=name,btn=b: self.menu(n,btn.mapToGlobal(pos)))
            self.grid.addWidget(b,i//4,i%4)

    def menu(self, name, pos):
        menu = QMenu(self)
        if name:
            menu.addAction(tr('수정'), lambda: self.save(name))
            menu.addAction(tr('삭제'), lambda: self.remove(name))
        menu.addAction(tr('초기화'), lambda: self.remove(None))
        menu.exec(pos)

    def remove(self, name):
        if name:
            del self.presets[name]
        else:
            self.presets = self.defaults.copy()
        settings().setValue('sizePresets',json.dumps(self.presets))
        self.buttons()
        self.manual()

    def save(self, name=None):
        dialog = QDialog(self)
        dialog.setWindowTitle(tr('프리셋'))
        form = QFormLayout(dialog)
        text = QLineEdit(name or '')
        text.setMaxLength(20)
        value = number(self.presets.get(name,self.limit()/1e6),0,999999,True)
        unit = combo(['KB','MB','GB'])
        unit.setCurrentIndex(1)
        form.addRow(tr('이름'),text)
        form.addRow(tr('목표 용량'), row(value,unit))
        actions = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        actions.accepted.connect(dialog.accept)
        actions.rejected.connect(dialog.reject)
        form.addRow(actions)
        while dialog.exec():
            key = text.text().strip()
            if not key or (key in self.presets and key != name) or not value.value():
                continue
            if name:
                del self.presets[name]
            self.presets[key] = value.value()*1000**(unit.currentIndex()-1)
            settings().setValue('sizePresets', json.dumps(self.presets))
            self.buttons()
            self.selected = None
            self.select(key)
            break

    def manual(self):
        self.selected = None
        for i in range(self.grid.count()):
            self.grid.itemAt(i).widget().setChecked(False)

    def select(self, name):
        if not name:
            self.save()
            return
        clear = self.selected == name
        self.manual()
        mb = self.presets[name]
        idx = 0 if mb < 1 else 2 if mb > 999999 else 1
        self.unit.setCurrentIndex(idx)
        self.amount.setValue(0 if clear else mb*1000**(1-idx))
        if not clear:
            self.selected = name
            self.grid.itemAt(list(self.presets).index(name)).widget().setChecked(True)

    def limit(self):
        return round(self.amount.value()*1000**(1+self.unit.currentIndex()))

    def full(self):
        self.set_crop(0,0,*self.original)

    def align_crop(self, index):
        width, height = self.original
        w, h = self.crop()[2:]
        x = (width-w) * (index%3) // 2
        y = (height-h) * (index//3) // 2
        self.set_crop(x, y, w, h, constrain=False)

    def set_crop(self,x,y,w,h,constrain=True):
        if constrain and self.ratio.currentIndex():
            a,b = map(int,self.ratio.currentText().split(':'))
            w,h = max(1,min(w,round(h*a/b))),max(1,min(h,round(w*b/a)))
        for box,v in zip(self.coords,(x,y,w,h)):
            box.setValue(v)

    def crop(self):
        return tuple(box.value() for box in self.coords)

    def link(self, horizontal):
        if self.lock.isChecked():
            w,h = self.crop()[2:]
            box = self.height_box if horizontal else self.width_box
            box.blockSignals(True)
            box.setValue(max(1,round(self.width_box.value()*h/w if horizontal else self.height_box.value()*w/h)))
            box.blockSignals(False)

    def output_size(self):
        w,h = self.crop()[2:]
        if self.res.currentIndex() == self.res.count()-1:
            return self.width_box.value(),self.height_box.value()
        factor = 1
        if self.res.currentData():
            factor = self.res.currentData()/min(w,h)
        elif self.res.currentIndex():
            factor = int(self.res.currentText()[:-1])/100
        return max(1,round(w*factor)),max(1,round(h*factor))

    def changed(self):
        return (self.crop() != (0,0,*self.original) or self.fmt.currentIndex() or
                self.quality.value()!=85 or self.fps.value() or self.start.value() or
                self.end.value()!=round(self.seconds,3) or self.audio.isChecked()!=self.has_audio or
                self.colors.value()!=256 or not self.alpha.isChecked() or not self.lock.isChecked())

    def restore(self):
        self.ratio.setCurrentIndex(0)
        self.full()
        self.fmt.setCurrentIndex(0)
        self.quality.setValue(85)
        self.start.setValue(0)
        self.end.setValue(self.seconds)
        self.fps.setValue(0)
        self.colors.setValue(256)
        self.audio.setChecked(self.has_audio)
        self.alpha.setChecked(True)
        self.lock.setChecked(True)
        self.link(True)
        self.folder = self.path.parent
        self.update_folder()
        if self.sender() == self.reset:
            self.amount.setValue(0)
            self.res.setCurrentIndex(0)

    def mode(self, advanced):
        if not advanced and self.left.isVisible() and (self.changed() or self.folder != self.path.parent):
            if QMessageBox.question(self,tr('심플'),tr('고급 설정을 초기화할까요?')) != QMessageBox.Yes:
                self.simple.setChecked(False)
                return
            self.restore()
        self.advanced.setChecked(advanced)
        self.simple.setChecked(not advanced)
        self.limit_row.setStretch(0, 0 if advanced else 1)
        self.limit_row.setStretch(1, 1 if advanced else 0)
        digits = self.amount.fontMetrics().horizontalAdvance('999999.999')
        self.amount.setMaximumWidth(16777215 if advanced else digits + 38)
        self.unit.setMaximumWidth(self.unit.sizeHint().width())
        for widget in (self.left,self.extra,self.reset,self.lock):
            widget.setVisible(advanced)
        if self.player and self.player.isPlaying() and not advanced:
            self.player.pause()
        self.setModal(not advanced)
        self.refresh()
        QTimer.singleShot(0,lambda: self.resize(1000,680) if advanced else self.resize(440,320))

    def refresh(self):
        self.preview.update()
        self.custom.setVisible(self.res.currentIndex()==self.res.count()-1)
        fmt = self.fmt.currentText()
        self.form.setRowVisible(self.colors,fmt=='gif')
        self.alpha.setVisible(fmt in ('gif','webp','png','tiff','ico'))
        self.audio.setVisible(self.has_audio and fmt!='gif')
        self.quality.setEnabled(not self.limit())
        x,y,w,h = self.crop()
        valid = x+w<=self.original[0] and y+h<=self.original[1] and (not self.seconds or self.end.value()>self.start.value())
        a,b = self.output_size()
        self.summary.setText(f'{a} × {b}' + (f'   ·   ≤ {self.limit()/1e6:g} MB' if self.limit() else ''))
        self.submit.setEnabled(bool(valid and (self.changed() or self.limit() or (a,b)!=self.original)))

    def run(self):
        if self.player and self.player.isPlaying():
            self.player.pause()
        fmt = self.fmt.currentText()
        opt = dict(kind='edit',formats=[fmt],crop=self.crop(),size=self.output_size(),limit=self.limit(),
                   start=self.start.value(),duration=self.end.value()-self.start.value(),
                   fps=self.fps.value(),quality=100 if self.limit() else self.quality.value(),
                   colors=self.colors.value(),audio=self.audio.isChecked(),alpha=self.alpha.isChecked())
        self.progress = QuickConvert([self.path],fmt,self.worker,opt,self.folder)
        self.progress.completed.connect(self.accept)
        self.progress.worker.status.connect(lambda _,text: self.progress.message.setText(text))
        self.progress.worker.finished.connect(self.recover)
        self.hide()
        self.progress.show()

    def recover(self):
        if self.progress.state != '완료':
            self.show()

