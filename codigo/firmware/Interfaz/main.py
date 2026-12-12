"""Panel de escritorio para la CLI del controlador STM32. Python 3.10+."""
import sys
import re
import time
import math
import unicodedata
from collections import deque
from pathlib import Path
from PyQt6 import QtCore, QtGui, QtWidgets as W

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    serial = None


def normalized(text):
    return ''.join(c for c in unicodedata.normalize('NFD', text.lower())
                   if unicodedata.category(c) != 'Mn')


DARK_COLORS = {
    '#F0EEDC': '#101923', '#262626': '#DCE7EF', '#3C4D0B': '#DDE3C2',
    '#B7B7B7': '#526476', '#2F6F73': '#7BC4C4', '#FBF0D7': '#343024',
    '#DDE3C2': '#263B31', '#5A7411': '#68862A', '#FFFFFF': '#182632',
    '#C1502E': '#F0A083', '#F8ECE4': '#3D2628', '#E7F0F0': '#294954',
    '#5A5B9F': '#B7B8F0',
}


def theme_color(color, dark):
    return DARK_COLORS.get(color, color) if dark else color


class OutputPlot(W.QWidget):
    quantities = [('Tensión', 'V'), ('Corriente', 'A'), ('Potencia', 'W')]

    def __init__(self):
        super().__init__()
        self.samples = deque(maxlen=1200)
        self.started = None
        self.quantity = 0
        self.dark = False
        self.setMinimumHeight(230)

    def clear(self):
        self.samples.clear()
        self.started = None
        self.update()

    def add_sample(self, voltage, current):
        now = time.monotonic()
        if self.started is None:
            self.started = now
        self.samples.append((now, voltage, current, voltage * current))
        self.update()

    def set_quantity(self, index):
        self.quantity = index
        self.update()

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QtGui.QColor(theme_color('#FFFFFF', self.dark)))
        chart = QtCore.QRectF(85, 35, max(1, self.width() - 110), max(1, self.height() - 80))
        name, unit = self.quantities[self.quantity]
        painter.setPen(QtGui.QColor(theme_color('#262626', self.dark)))
        painter.drawText(12, 22, f'{name} de salida ({unit})')
        painter.drawText(QtCore.QRectF(chart.left(), chart.bottom() + 24, chart.width(), 20),
                         QtCore.Qt.AlignmentFlag.AlignCenter, 'Tiempo desde el inicio del registro (s)')
        if not self.samples:
            painter.drawText(chart, QtCore.Qt.AlignmentFlag.AlignCenter, 'Esperando mediciones de salida…')
            return
        origin = self.started
        end = max(10.0, self.samples[-1][0] - origin)
        start = max(0.0, end - 600.0)
        visible = [sample for sample in self.samples if sample[0] - origin >= start]
        maximum = max(0.001, max(sample[self.quantity + 1] for sample in visible) * 1.1)
        for step in range(5):
            fraction = step / 4
            y = chart.bottom() - fraction * chart.height()
            x = chart.left() + fraction * chart.width()
            painter.setPen(QtGui.QColor(theme_color('#DDE3C2', self.dark)))
            painter.drawLine(QtCore.QPointF(chart.left(), y), QtCore.QPointF(chart.right(), y))
            painter.drawLine(QtCore.QPointF(x, chart.top()), QtCore.QPointF(x, chart.bottom()))
            painter.setPen(QtGui.QColor(theme_color('#262626', self.dark)))
            painter.drawText(QtCore.QRectF(0, y - 9, 77, 18),
                             QtCore.Qt.AlignmentFlag.AlignRight, f'{fraction * maximum:.3g}')
            painter.drawText(QtCore.QRectF(x - 30, chart.bottom() + 4, 60, 18),
                             QtCore.Qt.AlignmentFlag.AlignCenter, f'{start + fraction * (end - start):.0f}')
        path = QtGui.QPainterPath()
        previous = None
        last_point = None
        for sample in visible:
            point = QtCore.QPointF(chart.left() + (sample[0] - origin - start) / (end - start) * chart.width(),
                                  chart.bottom() - sample[self.quantity + 1] / maximum * chart.height())
            if previous is None or sample[0] - previous > 2:
                path.moveTo(point)
            else:
                path.lineTo(point)
            previous = sample[0]
            last_point = point
        painter.setPen(QtGui.QPen(QtGui.QColor(('#7BC4C4', '#F0C05A', '#B7B8F0')[self.quantity] if self.dark else ('#5A7411', '#2F6F73', '#5A5B9F')[self.quantity]), 2))
        painter.drawPath(path)
        painter.setBrush(QtGui.QColor(('#7BC4C4', '#F0C05A', '#B7B8F0')[self.quantity] if self.dark else ('#5A7411', '#2F6F73', '#5A5B9F')[self.quantity]))
        painter.drawEllipse(last_point, 3, 3)
        painter.drawText(QtCore.QRectF(chart.left(), 4, chart.width(), 24),
                         QtCore.Qt.AlignmentFlag.AlignRight,
                         f'Último valor: {visible[-1][self.quantity + 1]:.3f} {unit}')


class Panel(W.QMainWindow):
    def __init__(self, demo=False):
        super().__init__()
        self.demo = demo
        self.dark = False
        self.port = None
        self.pending = None
        self.queue = deque()
        self.matrix_waiting = False
        self.buffer = b''
        self.last_rx = 0
        self.last_measurement = 0
        self.last_poll = 0
        self.initialized = False
        self.output_voltage = None
        self.confirmed_mode = 'Desconocido'
        self.setWindowTitle('Controlador  de celdas de Litio')
        self.resize(1240, 880)
        root = W.QWidget()
        scroll = W.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(root)
        shell = W.QWidget()
        shell_layout = W.QHBoxLayout(shell)
        shell_layout.setContentsMargins(0, 0, 0, 0)
        shell_layout.addWidget(scroll, 1)
        self.theme_tabs = W.QTabBar()
        self.theme_tabs.setShape(W.QTabBar.Shape.RoundedEast)
        self.theme_tabs.addTab('Olive + Pacoty')
        self.theme_tabs.addTab('Modo oscuro')
        self.theme_tabs.setExpanding(False)
        self.theme_tabs.setToolTip('Cambiar la paleta de la interfaz')
        shell_layout.addWidget(self.theme_tabs, 0, QtCore.Qt.AlignmentFlag.AlignTop)
        self.setCentralWidget(shell)
        layout = W.QVBoxLayout(root)
        layout.setContentsMargins(24, 20, 24, 20)
        title = W.QLabel('CONTROLADOR  DE CELDAS')
        title.setObjectName('title')
        layout.addWidget(title)
        layout.addWidget(W.QLabel('Supervisión y control de bancos · STM32'))

        row = W.QHBoxLayout()
        self.ports = W.QComboBox()
        self.ports.setMinimumWidth(160)
        row.addWidget(self.ports)
        self.button(row, 'Actualizar puertos', self.refresh_ports)
        self.connect_button = self.button(row, 'Conectar', self.toggle_connection)
        row.addWidget(W.QLabel('115200 · 8N1'))
        row.addStretch()
        self.link = W.QLabel('DESCONECTADO')
        row.addWidget(self.link)
        layout.addLayout(row)
        self.alert = W.QLabel('Sin información de fallas.')
        self.alert.setObjectName('alert')
        self.alert.setWordWrap(True)
        layout.addWidget(self.alert)

        cards = W.QHBoxLayout()
        self.values = {}
        for key, title, unit in [('sum', 'SUMA DE BANCOS', 'V'), ('out', 'SALIDA · LEY DE OHM', 'V'),
                                 ('discharge', 'CORRIENTE DE DESCARGA', 'A')]:
            group = W.QGroupBox(title)
            col = W.QVBoxLayout(group)
            value = W.QLabel('— ' + unit)
            value.setObjectName('metric')
            col.addWidget(value)
            self.values[key] = value
            cards.addWidget(group)
        layout.addLayout(cards)
        self.age = W.QLabel('Mediciones: sin datos')
        layout.addWidget(self.age)

        middle = W.QHBoxLayout()
        setup = W.QGroupBox('Configuración y operación')
        config = W.QVBoxLayout(setup)
        r = W.QHBoxLayout()
        self.banks = self.spin(r, 'Bancos', 1, 4, 4)
        self.cells = self.spin(r, 'Celdas', 1, 7, 7)
        self.button(r, 'Inicializar', lambda: self.send(f'init{self.banks.value()}{self.cells.value()}'))
        config.addLayout(r)
        r = W.QHBoxLayout()
        self.resistance = self.spin(r, 'RL (mΩ)', 1000, 1000000, 47000)
        self.button(r, 'Activar descarga', lambda: self.send(f'activar descarga {self.resistance.value()}'))
        self.button(r, 'PRUEBA (sin chequeos eléctricos)', lambda: self.send('prueba'))
        config.addLayout(r)
        r = W.QHBoxLayout()
        self.button(r, 'Manual', lambda: self.send('manual'))
        self.target = self.spin(r, 'Objetivo (mV)', 0, 65535, 6500)
        self.button(r, 'Automático', lambda: self.send(f'auto {self.target.value()}'))
        self.button(r, 'Actualizar objetivo', lambda: self.send(f'objetivo {self.target.value()}'))
        config.addLayout(r)
        self.mode = W.QLabel('Modo confirmado: desconocido')
        config.addWidget(self.mode)
        self.controller_state = W.QLabel('Estado del controlador: desconocido')
        config.addWidget(self.controller_state)
        r = W.QHBoxLayout()
        self.button(r, 'Reiniciar / reposo', lambda: self.send('reiniciar'))
        self.button(r, 'Solicitar bypass', self.bypass, 'danger')
        config.addLayout(r)
        note = W.QLabel('Init para inicializar la plataforma. Activar descarga o PRUEBA antes de controlar.')
        note.setWordWrap(True)
        config.addWidget(note)
        middle.addWidget(setup, 3)

        group = W.QGroupBox('Mediciones y estados · CELL_NEG (mV)')
        grid = W.QVBoxLayout(group)
        self.table = W.QTableWidget(4, 9)
        self.table.setHorizontalHeaderLabels(['Banco', 'Tensión', *[f'C{i}' for i in range(1, 8)]])
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(W.QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(W.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setMinimumHeight(165)
        self.table.setMaximumHeight(190)
        grid.addWidget(self.table)
        self.scan = W.QLabel('Barrido: sin datos.')
        self.scan.setWordWrap(True)
        grid.addWidget(self.scan)
        middle.addWidget(group, 4)
        layout.addLayout(middle)

        matrix = W.QGroupBox('Control manual · matriz de botones')
        matrix_layout = W.QVBoxLayout(matrix)
        matrix_layout.addWidget(W.QLabel('Tocá una celda para alternar ON/OFF. El botón Banco controla todas sus celdas.'))
        buttons = W.QGridLayout()
        self.cell_buttons = {}
        self.bank_buttons = {}
        self.cell_states = {}
        self.demo_states = {(b, c): False for b in range(1, 5) for c in range(1, 8)}
        for c in range(1, 8):
            buttons.addWidget(W.QLabel(f'Celda {c}'), 0, c)
        for b in range(1, 5):
            bank_button = W.QPushButton(f'Banco {b} · —')
            bank_button.setMinimumWidth(bank_button.fontMetrics().horizontalAdvance('Banco 4 · PARCIAL') + 30)
            bank_button.clicked.connect(lambda _, bank=b: self.toggle_matrix(bank))
            buttons.addWidget(bank_button, b, 0)
            self.bank_buttons[b] = bank_button
            for c in range(1, 8):
                button = W.QPushButton('—')
                button.setMinimumWidth(70)
                button.clicked.connect(lambda _, bank=b, cell=c: self.toggle_matrix(bank, cell))
                self.cell_buttons[b, c] = button
                buttons.addWidget(button, b, c)
        matrix_layout.addLayout(buttons)
        self.matrix_hint = W.QLabel('Conectá, solicitá modo Manual y consultá Estado para habilitar los botones.')
        matrix_layout.addWidget(self.matrix_hint)
        layout.addWidget(matrix)

        plot_group = W.QGroupBox('Salida · evolución temporal')
        plot_layout = W.QVBoxLayout(plot_group)
        plot_controls = W.QHBoxLayout()
        plot_controls.addWidget(W.QLabel('Mostrar'))
        self.plot_quantity = W.QComboBox()
        self.plot_quantity.addItems(['Tensión (V)', 'Corriente (A)', 'Potencia (W)'])
        plot_controls.addWidget(self.plot_quantity)
        plot_controls.addStretch()
        plot_controls.addWidget(W.QLabel('Últimos 10 minutos'))
        self.output_plot = OutputPlot()
        self.plot_quantity.currentIndexChanged.connect(self.output_plot.set_quantity)
        self.button(plot_controls, 'Limpiar gráfico', self.output_plot.clear)
        plot_layout.addLayout(plot_controls)
        plot_layout.addWidget(self.output_plot)
        layout.addWidget(plot_group)

        console_group = W.QGroupBox('Consola serie')
        console_layout = W.QVBoxLayout(console_group)
        self.console = W.QPlainTextEdit()
        self.console.setReadOnly(True)
        self.console.setMaximumBlockCount(3000)
        self.console.setMinimumHeight(100)
        console_layout.addWidget(self.console)
        r = W.QHBoxLayout()
        self.command = W.QLineEdit()
        self.command.setPlaceholderText('Comando CLI, por ejemplo: medir, status, mux 3…')
        self.command.returnPressed.connect(self.submit)
        r.addWidget(self.command, 1)
        self.button(r, 'Enviar', self.submit)
        self.button(r, 'Medir', lambda: self.send('medir'))
        self.button(r, 'Estado', lambda: self.send('status'))
        self.button(r, 'Ayuda', lambda: self.send('help'))
        self.button(r, 'Guardar registro', self.save_log)
        console_layout.addLayout(r)
        layout.addWidget(console_group, 1)
        r = W.QHBoxLayout()
        self.live = W.QCheckBox('Actualizar mediciones y estados')
        self.live.setChecked(True)
        r.addWidget(self.live)
        r.addWidget(W.QLabel('Cada 500 ms tras inicializar'))
        r.addStretch()
        r.addWidget(W.QLabel('DEMO · datos ficticios' if demo else 'Los estados se actualizan con las respuestas de la placa'))
        layout.addLayout(r)
        self.base_stylesheet = '''
            QMainWindow, QWidget { background: #F0EEDC; color: #262626; font: 10pt "Segoe UI"; }
            QLabel#title { font-size: 18pt; font-weight: 700; color: #3C4D0B; }
            QGroupBox { border: 1px solid #B7B7B7; border-radius: 9px; margin-top: 14px; padding: 12px 8px 8px; }
            QGroupBox::title { subcontrol-origin: margin; left: 12px; color: #3C4D0B; }
            QLabel#metric { font-size: 25pt; font-weight: 600; color: #2F6F73; }
            QLabel#alert { background: #FBF0D7; border-radius: 6px; padding: 9px; color: #262626; }
            QPushButton { background: #DDE3C2; color: #3C4D0B; border: 1px solid #5A7411; border-radius: 5px; padding: 7px 11px; }
            QPushButton:hover { background: #5A7411; color: #FFFFFF; }
            QPushButton:pressed { background: #3C4D0B; color: #FFFFFF; }
            QPushButton:disabled { color: #262626; background: #F0EEDC; border-color: #B7B7B7; }
            QPushButton#danger { background: #C1502E; color: #FFFFFF; border-color: #C1502E; }
            QPushButton#danger:hover { background: #F8ECE4; color: #C1502E; }
            QLineEdit, QSpinBox, QComboBox { background: #FFFFFF; padding: 5px; border: 1px solid #B7B7B7; border-radius: 4px; selection-background-color: #2F6F73; selection-color: #FFFFFF; }
            QComboBox QAbstractItemView { background: #FFFFFF; selection-background-color: #DDE3C2; selection-color: #3C4D0B; }
            QPlainTextEdit, QTableWidget { background: #FFFFFF; color: #262626; border: 1px solid #B7B7B7; gridline-color: #DDE3C2; font-family: Consolas; selection-background-color: #E7F0F0; selection-color: #262626; }
            QHeaderView::section { background: #DDE3C2; color: #3C4D0B; padding: 5px; border: none; }
            QCheckBox::indicator { width: 15px; height: 15px; border: 1px solid #5A7411; border-radius: 3px; background: #FFFFFF; }
            QCheckBox::indicator:checked { background: #5A7411; }
            QScrollArea { border: none; }
            QTabBar::tab { background: #DDE3C2; color: #3C4D0B; padding: 14px 9px; border: 1px solid #B7B7B7; }
            QTabBar::tab:selected { background: #2F6F73; color: #FFFFFF; }
        '''
        self.theme_tabs.currentChanged.connect(self.set_theme)
        self.set_theme(0)
        self.refresh_ports()
        self.reset_values()
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(30)
        if demo:
            self.link.setText('DEMO · DATOS FICTICIOS')
            self.connect_button.setEnabled(False)

    def set_theme(self, index):
        self.dark = index == 1
        stylesheet = self.base_stylesheet
        if self.dark:
            stylesheet = re.sub(r'#[0-9A-F]{6}', lambda match: theme_color(match[0], True), stylesheet)
            stylesheet += """
                QPushButton:hover, QPushButton:pressed { color: #FFFFFF; }
                QPushButton#danger { background: #8B3C2C; color: #FFFFFF; border-color: #F0A083; }
                QPushButton#danger:hover { background: #A14E39; color: #FFFFFF; }
                QTabBar::tab:selected { background: #2F6F73; color: #FFFFFF; }
            """
        self.setStyleSheet(stylesheet)
        self.output_plot.dark = self.dark
        self.output_plot.update()
        self.refresh_alert_style()
        self.update_matrix()
        for row in range(self.table.rowCount()):
            for col in range(self.table.columnCount()):
                item = self.table.item(row, col)
                if item is not None:
                    state = item.data(QtCore.Qt.ItemDataRole.UserRole + 1)
                    item.setForeground(QtGui.QColor(self.state_color(state == 'ON')))

    def state_color(self, active):
        if self.dark:
            return '#DDE3C2' if active else '#DCE7EF'
        return '#3C4D0B' if active else '#262626'

    def refresh_alert_style(self):
        if self.alert.property('fault'):
            background = theme_color('#F8ECE4', self.dark)
            foreground = theme_color('#C1502E', self.dark)
            self.alert.setStyleSheet(f'background: {background}; color: {foreground}; padding: 9px;')

    def button(self, layout, text, callback, name=''):
        btn = W.QPushButton(text)
        btn.setObjectName(name)
        btn.clicked.connect(callback)
        layout.addWidget(btn)
        return btn

    def spin(self, layout, label, low, high, value):
        layout.addWidget(W.QLabel(label))
        spin = W.QSpinBox()
        spin.setRange(low, high)
        spin.setValue(value)
        layout.addWidget(spin)
        return spin

    def log(self, text):
        self.console.appendPlainText(time.strftime('%H:%M:%S') + '  ' + text)

    def reset_values(self):
        self.output_voltage = None
        self.output_plot.clear()
        self.cell_states.clear()
        self.last_measurement = 0
        self.confirmed_mode = 'Desconocido'
        self.mode.setText('Modo confirmado: desconocido')
        self.controller_state.setText('Estado del controlador: desconocido')
        self.scan.setText('Barrido: sin datos · valores CELL_NEG')
        for key, value in self.values.items():
            value.setText('— ' + ('A' if key == 'discharge' else 'V'))
        for row in range(4):
            for col in range(9):
                self.table.setItem(row, col, W.QTableWidgetItem(f'B{row + 1}' if col == 0 else '—'))
        self.update_matrix()

    def refresh_ports(self):
        selected = self.ports.currentText()
        self.ports.clear()
        if serial:
            self.ports.addItems([p.device for p in list_ports.comports()])
        if selected:
            self.ports.setCurrentText(selected)

    def toggle_connection(self):
        if self.port:
            self.disconnect()
            return
        if serial is None:
            W.QMessageBox.information(self, 'Dependencia pendiente', 'Instalá pySerial con: python -m pip install -r requirements.txt')
            return
        if not self.ports.currentText():
            self.log('Seleccioná un puerto COM y cerrá PuTTY si está usándolo.')
            return
        try:
            self.port = serial.Serial(self.ports.currentText(), 115200, timeout=0, write_timeout=0.2)
            self.buffer = b''
            self.last_rx = time.monotonic()
            self.reset_values()
            self.link.setText('CONECTADO · esperando datos')
            self.connect_button.setText('Desconectar')
            self.ports.setEnabled(False)
            self.log('Conectado. No se inicializa ni activa el circuito automáticamente.')
        except Exception as exc:
            self.port = None
            self.log(f'No se pudo conectar: {exc}')

    def disconnect(self):
        if self.port:
            self.port.close()
        self.port = None
        self.queue.clear()
        self.matrix_waiting = False
        self.pending = None
        self.buffer = b''
        self.initialized = False
        self.connect_button.setText('Conectar')
        self.ports.setEnabled(True)
        self.link.setText('DESCONECTADO')
        self.reset_values()

    def submit(self):
        command = self.command.text().strip()
        if command:
            self.send(command)
            self.command.clear()

    def send(self, command):
        try:
            encoded = command.encode('ascii')
        except UnicodeEncodeError:
            self.log('La CLI acepta comandos ASCII.')
            return
        if len(encoded) > 63 or '\r' in command or '\n' in command:
            self.log('Usá un único comando de hasta 63 caracteres.')
            return
        if not self.port and not self.demo:
            self.log('Conectá un puerto antes de enviar comandos.')
            return
        if len(self.queue) >= 20:
            self.log('Cola llena. Esperá las respuestas de la placa.')
            return
        self.queue.append(command)

    def bypass(self):
        self.queue.clear()
        self.send('apagar')

    def update_matrix(self):
        enabled = (bool(self.port) or self.demo) and self.confirmed_mode == 'Manual'
        busy = self.matrix_busy()
        for (bank, cell), button in self.cell_buttons.items():
            state = self.cell_states.get((bank, cell))
            button.setText('—' if state is None else ('ON' if state else 'OFF'))
            button.setEnabled(enabled and not busy and state is not None)
            self.color_matrix_button(button, state)
            button.setToolTip(f'Banco {bank}, celda {cell}: ' + ('sin estado recibido' if state is None else ('apagar' if state else 'encender')))
        for bank, button in self.bank_buttons.items():
            states = [state for (b, _), state in self.cell_states.items() if b == bank]
            all_on = bool(states) and all(states)
            label = '—' if not states else ('ON' if all_on else ('PARCIAL' if any(states) else 'OFF'))
            button.setText(f'Banco {bank} · {label}')
            button.setEnabled(enabled and not busy and bool(states))
            self.color_matrix_button(button, all_on)
            button.setToolTip('Apagar todas las celdas' if all_on else 'Encender todas las celdas')
        self.matrix_hint.setText('Esperando respuesta y actualización de estados…' if busy else
                                ('Verde: ON confirmado · OFF: apagado · —: sin estado / no configurada' if enabled else
                                 'Conectá y solicitá modo Manual para habilitar la matriz.'))

    def matrix_busy(self):
        read_only = {'medir', 'status'}
        return (self.matrix_waiting
                or (self.pending is not None and self.pending[0] not in read_only)
                or any(command not in read_only for command in self.queue))

    def color_matrix_button(self, button, active):
        style = ('background: #5A7411; border-color: #DDE3C2; color: #FFFFFF;' if self.dark else
                 'background: #5A7411; border-color: #3C4D0B; color: #FFFFFF;') if active else ''
        if button.styleSheet() != style:
            button.setStyleSheet(style)

    def toggle_matrix(self, bank, cell=None):
        if not (self.port or self.demo) or self.confirmed_mode != 'Manual' or self.matrix_busy():
            return
        if cell is not None:
            state = self.cell_states.get((bank, cell))
            if state is None:
                return
            command = f'c {bank} {cell} {"off" if state else "on"}'
        else:
            states = [state for (b, _), state in self.cell_states.items() if b == bank]
            if not states:
                return
            command = f'b {bank} {"off" if all(states) else "on"}'
        # Conservar el comando en curso, pero reemplazar las lecturas en cola
        # por la acción y una lectura de estado posterior.
        self.queue.clear()
        self.matrix_waiting = True
        self.send(command)
        self.send('status')
        self.update_matrix()

    def parse_line(self, line):
        text = normalized(line.strip())
        if text.startswith(('procesando:', 'suma de tension de los bancos:')):
            self.output_voltage = None
        if text in ('balanceitor conectado', 'cell controller ready'):
            self.initialized = False
            self.reset_values()
        if text.startswith('falla:'):
            self.controller_state.setText('Estado del controlador: FALLA')
            self.confirmed_mode = 'Desconocido'
            self.alert.setText(line)
            self.alert.setProperty('fault', True)
            self.refresh_alert_style()
        if 'ok: modo manual' in text:
            self.confirmed_mode = 'Manual'
        elif 'ok: automatico solicitado' in text:
            self.confirmed_mode = 'Automático'
        elif 'ok: matriz configurada' in text or 'ok: controlador en reposo' in text:
            self.reset_values()
            self.confirmed_mode = 'Reposo'
            self.controller_state.setText('Estado del controlador: REPOSO')
            if text.startswith('ok: matriz configurada'):
                self.initialized = True
                self.last_poll = time.monotonic()
        elif text.startswith('ok: modo prueba'):
            self.controller_state.setText('Estado del controlador: PRUEBA')
            self.confirmed_mode = 'Manual'
        elif 'ok: circuito activo' in text:
            self.controller_state.setText('Estado del controlador: ACTIVO')
            self.confirmed_mode = 'Activo · solicitar Manual o Automático'
        self.mode.setText('Modo confirmado: ' + self.confirmed_mode)
        patterns = [('sum', r'suma de tension de los bancos: (\d+) mv'),
                    ('out', r'tension en la salida por ley de ohm: (\d+) mv'),
                    ('discharge', r'corriente de descarga: (\d+) ma')]
        for key, pattern in patterns:
            match = re.fullmatch(pattern, text)
            if match:
                value = int(match[1]) / 1000
                self.values[key].setText(f'{value:.3f} ' + ('A' if key == 'discharge' else 'V'))
                if key == 'out':
                    self.output_voltage = value
                elif key == 'discharge' and self.output_voltage is not None:
                    self.output_plot.add_sample(self.output_voltage, value)
                    self.output_voltage = None
                self.last_measurement = time.monotonic()
        match = re.fullmatch(r'banco (\d+): (\d+) mv', text)
        if match and 1 <= int(match[1]) <= 4:
            self.table.item(int(match[1]) - 1, 1).setText(f'{int(match[2]) / 1000:.3f} V')
        match = re.fullmatch(r'banco (\d+), celda (\d+): cell_neg = (\d+) mv', text)
        if match and 1 <= int(match[1]) <= 4 and 1 <= int(match[2]) <= 7:
            item = self.table.item(int(match[1]) - 1, int(match[2]) + 1)
            item.setData(QtCore.Qt.ItemDataRole.UserRole, match[3])
            state = item.data(QtCore.Qt.ItemDataRole.UserRole + 1) or '?'
            item.setText(f'{match[3]} · {state}')
        match = re.match(r'banco (\d+): (c1=.*)', text)
        if match and 1 <= int(match[1]) <= 4:
            row = int(match[1]) - 1
            self.cell_states = {key: value for key, value in self.cell_states.items() if key[0] != row + 1}
            self.table.item(row, 0).setText(f'B{row + 1} · ' + ('ON' if 'banco_sw=on' in text else 'OFF'))
            for cell, state in re.findall(r'c([1-7])=(on|off)', match[2]):
                self.cell_states[row + 1, int(cell)] = state == 'on'
                item = self.table.item(row, int(cell) + 1)
                item.setData(QtCore.Qt.ItemDataRole.UserRole + 1, state.upper())
                item.setText(f'{item.data(QtCore.Qt.ItemDataRole.UserRole) or "—"} · {state.upper()}')
                item.setForeground(QtGui.QColor(self.state_color(state == 'on')))
        if text.startswith('barrido cell_neg:'):
            self.scan.setText(line + ' · antigüedad informada por STM32 al consultar')

    def consume(self, data):
        self.buffer += data
        if len(self.buffer) > 65536:
            raise RuntimeError('Respuesta demasiado grande o sin terminadores de línea')
        while self.buffer:
            # El prompt puede llegar junto con un aviso asíncrono.
            if self.buffer.startswith(b'>'):
                self.buffer = self.buffer[1:].lstrip(b' ')
                self.pending = None
                continue
            if b'\n' not in self.buffer:
                break
            raw, self.buffer = self.buffer.split(b'\n', 1)
            line = raw.decode('utf-8', errors='replace').strip('\r')
            self.log('RX  ' + line)
            self.parse_line(line)

    def tick(self):
        now = time.monotonic()
        connected = bool(self.port) or self.demo
        age = now - self.last_measurement if self.last_measurement else None
        self.age.setText('Mediciones: sin datos' if age is None else f'Última medición recibida hace {age:.1f} s' + (' · DATOS ANTIGUOS' if age > 3 else ''))
        try:
            if self.port and self.port.in_waiting:
                self.last_rx = now
                self.consume(self.port.read(min(self.port.in_waiting, 8192)))
                self.link.setText('CONECTADO · recibiendo')
            if self.pending and now - self.pending[1] > 4:
                self.log('Tiempo de espera agotado. Se pausa la consulta; reconectá para resincronizar la CLI.')
                self.live.setChecked(False)
                self.disconnect()
                return
            if self.port and now - self.last_rx > 3:
                self.link.setText('CONECTADO · sin datos recientes')
            if not self.pending and not self.queue:
                self.matrix_waiting = False
            if (connected and self.initialized and self.live.isChecked()
                    and not self.pending and not self.queue and now - self.last_poll >= 0.5):
                self.last_poll = now
                self.queue.extend(['medir', 'status'])
            if connected and not self.pending and self.queue:
                command = self.queue.popleft()
                self.log('TX  ' + command)
                self.pending = (command, now)
                if self.demo:
                    self.simulate(command, now)
                    self.pending = None
                else:
                    self.port.write((command + '\r').encode('ascii'))
        except Exception as exc:
            self.log(f'Error de comunicación: {exc}')
            self.disconnect()
        self.update_matrix()

    def simulate(self, command, now):
        if command == 'medir':
            lines = [f'Suma de tensión de los bancos: {int(14500 + 100 * math.sin(now))} mV',
                     'Tensión en la salida por ley de ohm: 14210 mV',
                     'Corriente de descarga: 1421 mA',
                     'Barrido CELL_NEG: ultimo barrido realizado hace 180 ms']
            for bank in range(1, 5):
                lines.append(f'Banco {bank}: {3600 + bank * 10} mV')
                for cell in range(1, 8):
                    lines.append(f'Banco {bank}, celda {cell}: CELL_NEG = {400 + cell * 430} mV')
        elif command == 'status':
            lines = [f'BANCO {bank}: ' + ' | '.join(f'C{c}={"ON" if self.demo_states[bank, c] else "OFF"}' for c in range(1, 8)) + ' | BANCO_SW=OFF' for bank in range(1, 5)]
        elif re.fullmatch(r'c [1-4] [1-7] (on|off)', command):
            _, bank, cell, state = command.split()
            self.demo_states[int(bank), int(cell)] = state == 'on'
            lines = ['OK']
        elif re.fullmatch(r'b [1-4] (on|off)', command):
            _, bank, state = command.split()
            for cell in range(1, 8):
                self.demo_states[int(bank), cell] = state == 'on'
            lines = ['OK']
        elif command.startswith('init'):
            lines = ['OK: matriz configurada']
        elif re.fullmatch(r'activar descarga [0-9]+', command):
            lines = ['OK: circuito activo en DESCARGA']
        elif command == 'prueba':
            lines = ['OK: modo PRUEBA, sin chequeos electricos']
        elif command == 'manual':
            lines = ['OK: modo manual, bypass solicitado']
        elif command.startswith('auto '):
            lines = ['OK: automatico solicitado, objetivo en mV registrado']
        else:
            lines = ['DEMO: comando registrado; simulación de mediciones, sin modelo eléctrico ni actuación.']
        for line in lines:
            self.log('DEMO RX  ' + line)
            self.parse_line(line)

    def save_log(self):
        path, _ = W.QFileDialog.getSaveFileName(self, 'Guardar registro', 'registro-controlador.txt', 'Texto (*.txt)')
        if path:
            try:
                Path(path).write_text(self.console.toPlainText(), encoding='utf-8')
            except OSError as exc:
                W.QMessageBox.warning(self, 'No se pudo guardar', str(exc))

    def closeEvent(self, event):
        self.disconnect()
        event.accept()


if __name__ == '__main__':
    app = W.QApplication(sys.argv)
    window = Panel(demo='--demo' in sys.argv)
    window.show()
    sys.exit(app.exec())
