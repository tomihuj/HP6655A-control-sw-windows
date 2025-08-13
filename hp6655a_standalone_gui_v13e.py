
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HP 6655A – Standalone GPIB GUI (v13, indicators + stats + screenshot + profiles + settings)
Model profile: HP 6655A 0–120 V, 0–4 A; OVP max 132 V

Install:
    pip install pyvisa PyQt5 pyqtgraph numpy
Run:
    python hp6655a_standalone_gui_v13.py
"""
import sys, os, time, csv, json, threading, traceback
from datetime import datetime

import numpy as np
import pyvisa

from PyQt5 import QtCore, QtWidgets, QtGui
import pyqtgraph as pg

APP_NAME = "HP6655A-GPIB"
APP_DIR = os.path.join(os.path.expanduser("~"), ".hp6655a_gui")
LOG_DIR = os.path.join(os.path.expanduser("~"), "hp6655a_logs")
PRESETS_PATH = os.path.join(APP_DIR, "presets.json")
SETTINGS_PATH = os.path.join(APP_DIR, "last_settings.json")

# ----- Model profile (HP 6655A) -----
MODEL_NAME = "HP 6655A"
MAX_VOLT = 120.0     # operating max
MAX_CURR = 4.0
OVP_MAX = 132.0      # downprogrammer exists; OVP ceiling

os.makedirs(APP_DIR, exist_ok=True)
os.makedirs(LOG_DIR, exist_ok=True)


def clamp(value, lo, hi):
    return max(lo, min(hi, value))


class VisaSession:
    def __init__(self, resource: str, backend: str):
        self.resource_name = resource
        self.backend = backend
        self.rm = None
        self.handle = None

    def open(self):
        self.close()
        self.rm = pyvisa.ResourceManager() if not self.backend else pyvisa.ResourceManager(self.backend)
        self.handle = self.rm.open_resource(self.resource_name)
        self.handle.timeout = 5000
        try:
            self.handle.write_termination = "\n"
            self.handle.read_termination = "\n"
        except Exception:
            pass
        return self.handle

    def close(self):
        try:
            if self.handle is not None:
                self.handle.close()
        except Exception:
            pass
        finally:
            self.handle = None
        try:
            if self.rm is not None:
                self.rm.close()
        except Exception:
            pass
        finally:
            self.rm = None


class InstrumentThread(QtCore.QThread):
    data = QtCore.pyqtSignal(float, float, float, float)  # t, V, I, P
    status_text = QtCore.pyqtSignal(str)
    log = QtCore.pyqtSignal(str)
    finished_clean = QtCore.pyqtSignal()
    stat_bits = QtCore.pyqtSignal(int, int)  # (OPER_COND, QUES_COND)
    outp_state = QtCore.pyqtSignal(bool)

    def __init__(self, resource, backend, sample_rate, duration, voltage, current_limit,
                 ramp_enable, ramp_step, ramp_delay, output_on, output_off_after,
                 auto_reconnect, safety_rampdown, parent=None):
        super().__init__(parent)
        self._stop = threading.Event()
        self.session = VisaSession(resource, backend)
        self.sample_rate = max(0.1, float(sample_rate))
        self.duration = float(duration)
        # enforce model limits
        self.voltage = clamp(float(voltage), 0.0, MAX_VOLT)
        self.current_limit = clamp(float(current_limit), 0.0, MAX_CURR)
        self.ramp_enable = bool(ramp_enable)
        self.ramp_step = abs(float(ramp_step)) if ramp_step else 0.2
        self.ramp_delay = max(0.0, float(ramp_delay))
        self.output_on = bool(output_on)
        self.output_off_after = bool(output_off_after)
        self.auto_reconnect = bool(auto_reconnect)
        self.safety_rampdown = bool(safety_rampdown)

    def stop(self):
        self._stop.set()

    def _log(self, msg):
        self.log.emit(msg)

    def _reconnect(self):
        if not self.auto_reconnect:
            return False
        self._log("Attempting auto-reconnect...")
        for attempt in range(1, 4):
            try:
                time.sleep(0.5 * attempt)
                self.session.open()
                self._log(f"Reconnected on attempt {attempt}.")
                return True
            except Exception as e:
                self._log(f"Reconnect attempt {attempt} failed: {e}")
        return False

    def _safe_ramp(self, target: float, step: float, delay: float):
        target = clamp(target, 0.0, MAX_VOLT)
        try:
            v_now = float(self.session.handle.query("VOLT?"))
        except Exception:
            v_now = None
        if v_now is None or not np.isfinite(v_now):
            try:
                self.session.handle.write(f"VOLT {target}")
            except Exception:
                pass
            return

        if v_now < target:
            vv = v_now
            while vv < target and not self._stop.is_set():
                vv = min(target, vv + step); self.session.handle.write(f"VOLT {vv}"); time.sleep(delay)
        else:
            vv = v_now
            while vv > target and not self._stop.is_set():
                vv = max(target, vv - step); self.session.handle.write(f"VOLT {vv}"); time.sleep(delay)

    def run(self):
        t0 = time.time()
        try:
            self._log(f"[{MODEL_NAME}] Opening VISA session ({'default' if not self.session.backend else self.session.backend}) to {self.session.resource_name}")
            self.session.open()
            try:
                self.session.handle.write("*CLS")
            except Exception:
                self._log("Warning: *CLS not supported")

            try:
                idn = self.session.handle.query("*IDN?").strip()
                self._log(f"*IDN? -> {idn}")
            except Exception as e:
                self._log(f"*IDN? failed: {e} (OK)")

            v_set = clamp(self.voltage, 0.0, MAX_VOLT)
            i_set = clamp(self.current_limit, 0.0, MAX_CURR)
            if v_set != self.voltage:
                self._log(f"Requested voltage {self.voltage} V exceeds {MAX_VOLT} V; clamped to {v_set} V")
            if i_set != self.current_limit:
                self._log(f"Requested current {self.current_limit} A exceeds {MAX_CURR} A; clamped to {i_set} A")

            self.session.handle.write(f"CURR {i_set}")
            if self.ramp_enable:
                self._log(f"Ramping to {v_set} V (step {self.ramp_step} V, delay {self.ramp_delay} s)")
                self._safe_ramp(v_set, self.ramp_step, self.ramp_delay)
            else:
                self.session.handle.write(f"VOLT {v_set}")

            self.session.handle.write("OUTP ON" if self.output_on else "OUTP OFF")

            period = 1.0 / self.sample_rate
            self._log(f"Sampling at {self.sample_rate} Hz for {self.duration} s")
            k = 0
            while (time.time() - t0) < self.duration and not self._stop.is_set():
                try:
                    v = float(self.session.handle.query("MEAS:VOLT?"))
                except Exception as e:
                    self._log(f"Voltage read failed: {e}")
                    if self._reconnect():
                        continue
                    try:
                        v = float(self.session.handle.query("VOLT?"))
                    except Exception as e2:
                        self._log(f"VOLT? fallback failed: {e2}")
                        v = float('nan')

                try:
                    i = float(self.session.handle.query("MEAS:CURR?"))
                except Exception as e:
                    self._log(f"Current read failed: {e}")
                    if self._reconnect():
                        continue
                    try:
                        i = float(self.session.handle.query("CURR?"))
                    except Exception as e2:
                        self._log(f"CURR? fallback failed: {e2}")
                        i = float('nan')

                p = v * i if (np.isfinite(v) and np.isfinite(i)) else float('nan')
                t = time.time() - t0
                self.data.emit(t, v, i, p)

                # Query status every 5th sample to drive LEDs
                if k % 5 == 0:
                    try:
                        oper = int(float(self.session.handle.query("STAT:OPER:COND?")))
                        ques = int(float(self.session.handle.query("STAT:QUES:COND?")))
                        self.stat_bits.emit(oper, ques)
                    except Exception:
                        pass
                if k % 8 == 0:
                    try:
                        outp = self.session.handle.query("OUTP?").strip()
                        self.outp_state.emit(outp in ("1","ON","on"))
                    except Exception:
                        pass
                k += 1

                # keep period
                t_next = t0 + (int((time.time() - t0) / period) + 1) * period
                sleep_s = max(0.0, t_next - time.time())
                if self._stop.wait(sleep_s):
                    break

        except Exception as e:
            tb = traceback.format_exc()
            self.status_text.emit(f"ERROR: {e}")
            self._log(tb)
            try:
                rm = pyvisa.ResourceManager() if not self.session.backend else pyvisa.ResourceManager(self.session.backend)
                self._log(f"Available VISA resources: {rm.list_resources()}")
                rm.close()
            except Exception as e2:
                self._log(f"Could not list VISA resources: {e2}")
        finally:
            try:
                if self.safety_rampdown:
                    self._log("Safety ramp-down to 0 V")
                    try:
                        self._safe_ramp(0.0, max(0.05, self.ramp_step), max(0.01, self.ramp_delay))
                    except Exception as e:
                        self._log(f"Ramp-down failed: {e}")
                if self.output_off_after:
                    self._log("Turning output OFF after run")
                    self.session.handle.write("OUTP OFF")
            except Exception:
                pass
            self.session.close()
            self.finished_clean.emit()


class ProfileThread(QtCore.QThread):
    data = QtCore.pyqtSignal(float, float, float, float)  # t, V, I, P
    log = QtCore.pyqtSignal(str)
    finished_clean = QtCore.pyqtSignal()
    stat_bits = QtCore.pyqtSignal(int, int)
    outp_state = QtCore.pyqtSignal(bool)

    def __init__(self, resource, backend, steps, sample_rate, output_off_after, safety_rampdown):
        super().__init__()
        self._stop = threading.Event()
        self.session = VisaSession(resource, backend)
        self.steps = steps  # list of dicts with v,i,dt,step,delay
        self.sample_rate = max(0.1, float(sample_rate))
        self.output_off_after = bool(output_off_after)
        self.safety_rampdown = bool(safety_rampdown)

    def stop(self):
        self._stop.set()

    def _log(self, msg):
        self.log.emit(msg)

    def _safe_ramp(self, target: float, step: float, delay: float):
        target = clamp(target, 0.0, MAX_VOLT)
        try:
            v_now = float(self.session.handle.query("VOLT?"))
        except Exception:
            v_now = None
        if v_now is None or not np.isfinite(v_now):
            try:
                self.session.handle.write(f"VOLT {target}")
            except Exception:
                pass
            return

        if v_now < target:
            vv = v_now
            while vv < target and not self._stop.is_set():
                vv = min(target, vv + step); self.session.handle.write(f"VOLT {vv}"); time.sleep(delay)
        else:
            vv = v_now
            while vv > target and not self._stop.is_set():
                vv = max(target, vv - step); self.session.handle.write(f"VOLT {vv}"); time.sleep(delay)

    def run(self):
        t0 = time.time()
        try:
            self._log("Opening VISA for profile run")
            self.session.open()
            try: self.session.handle.write("*CLS")
            except Exception: pass
            self.session.handle.write("OUTP ON")
            period = 1.0 / self.sample_rate
            for idx, st in enumerate(self.steps):
                if self._stop.is_set(): break
                v = clamp(float(st.get("v", 0.0)), 0.0, MAX_VOLT)
                i = clamp(float(st.get("i", 0.0)), 0.0, MAX_CURR)
                dt = max(0.0, float(st.get("dt", 0.0)))
                step = max(0.0, float(st.get("step", 0.0)))
                delay = max(0.0, float(st.get("delay", 0.0)))
                self._log(f"Step {idx+1}/{len(self.steps)}: V={v} V, I={i} A, T={dt} s, ramp step={step} V, delay={delay} s")

                self.session.handle.write(f"CURR {i}")
                if step > 0.0:
                    self._safe_ramp(v, step, delay)
                else:
                    self.session.handle.write(f"VOLT {v}")

                # dwell and sample
                t_start = time.time()
                k = 0
                while (time.time() - t_start) < dt and not self._stop.is_set():
                    try:
                        vv = float(self.session.handle.query("MEAS:VOLT?"))
                    except Exception:
                        try: vv = float(self.session.handle.query("VOLT?"))
                        except Exception: vv = float('nan')
                    try:
                        ii = float(self.session.handle.query("MEAS:CURR?"))
                    except Exception:
                        try: ii = float(self.session.handle.query("CURR?"))
                        except Exception: ii = float('nan')
                    pp = vv * ii if (np.isfinite(vv) and np.isfinite(ii)) else float('nan')
                    t = time.time() - t0
                    self.data.emit(t, vv, ii, pp)

                    if k % 5 == 0:
                        try:
                            oper = int(float(self.session.handle.query("STAT:OPER:COND?")))
                            ques = int(float(self.session.handle.query("STAT:QUES:COND?")))
                            self.stat_bits.emit(oper, ques)
                        except Exception:
                            pass
                    if k % 8 == 0:
                        try:
                            outp = self.session.handle.query("OUTP?").strip()
                            self.outp_state.emit(outp in ("1","ON","on"))
                        except Exception:
                            pass
                    k += 1

                    t_next = time.time() + period
                    sleep_s = max(0.0, t_next - time.time())
                    if self._stop.wait(sleep_s):
                        break

        except Exception as e:
            self._log("Profile ERROR: " + str(e))
            self._log(traceback.format_exc())
        finally:
            try:
                if self.safety_rampdown:
                    self._log("Profile: ramp-down to 0 V")
                    try:
                        self._safe_ramp(0.0, 0.1, 0.02)
                    except Exception:
                        pass
                if self.output_off_after:
                    self._log("Profile: OUTP OFF")
                    self.session.handle.write("OUTP OFF")
            except Exception:
                pass
            self.session.close()
            self.finished_clean.emit()


def help_button(text: str) -> QtWidgets.QToolButton:
    btn = QtWidgets.QToolButton()
    btn.setText("?")
    btn.setCursor(QtCore.Qt.WhatsThisCursor)
    btn.setToolTip(text)
    btn.setStyleSheet("QToolButton{font-weight:700; width:18px; height:18px; border:1px solid #888; border-radius:9px;}")
    btn.setAutoRaise(True)
    return btn


def led(color_off="#666", size=10):
    w = QtWidgets.QLabel()
    w.setFixedSize(size, size)
    w.setStyleSheet(f"QLabel{{background:{color_off}; border-radius:{size//2}px; border:1px solid #333;}}")
    return w


def set_led(widget, on, color_on="#2ecc71", color_off="#555"):
    size = widget.width()
    col = color_on if on else color_off
    widget.setStyleSheet(f"QLabel{{background:{col}; border-radius:{size//2}px; border:1px solid #333;}}")


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{MODEL_NAME} – GPIB Standalone GUI (v13)")
        self.setMinimumSize(1280, 860)

        self._build_ui()
        self._load_last_settings()
        self.power_check.setChecked(True)
        self._connect_signals()
        self._install_shortcuts()

        self.worker = None
        self.profile_worker = None

        # idle preview polling
        self.preview_timer = QtCore.QTimer(self); self.preview_timer.timeout.connect(self._preview_poll); self.preview_timer.start(1000)

    # ===== UI build =====
    def _build_ui(self):
        tabs = QtWidgets.QTabWidget(self)
        self.setCentralWidget(tabs)

        # ===== Measure TAB =====
        measure_tab = QtWidgets.QWidget()
        tabs.addTab(measure_tab, "Measure")
        m_layout = QtWidgets.QVBoxLayout(measure_tab)

        banner = QtWidgets.QLabel(f"Active model: {MODEL_NAME}  •  Voltage 0–{MAX_VOLT} V  •  Current 0–{MAX_CURR} A  •  OVP max {OVP_MAX} V")
        banner.setStyleSheet("QLabel{font-weight:600; padding:6px;}")
        m_layout.addWidget(banner)

        grid = QtWidgets.QGridLayout()
        row = 0

        self.resource_edit = QtWidgets.QLineEdit("GPIB0::1::INSTR")
        grid.addWidget(QtWidgets.QLabel("VISA resource:"), row, 0)
        grid.addWidget(self.resource_edit, row, 1)
        grid.addWidget(help_button("Identifikátor prístroja vo VISA. Pre NI GPIB-USB-HS to býva GPIB0::1::INSTR."), row, 2); row += 1

        self.backend_combo = QtWidgets.QComboBox(); self.backend_combo.addItems(["VISA default", "@py (pyvisa-py)"])
        grid.addWidget(QtWidgets.QLabel("Backend:"), row, 0)
        grid.addWidget(self.backend_combo, row, 1)
        grid.addWidget(help_button("Knižnica na komunikáciu: predvolené (NI VISA) alebo čistý Python backend @py."), row, 2); row += 1

        self.voltage_spin = QtWidgets.QDoubleSpinBox(); self.voltage_spin.setRange(0, MAX_VOLT); self.voltage_spin.setValue(12.0); self.voltage_spin.setDecimals(3); self.voltage_spin.setSuffix(" V")
        grid.addWidget(QtWidgets.QLabel("Voltage setpoint:"), row, 0)
        grid.addWidget(self.voltage_spin, row, 1)
        grid.addWidget(help_button("Programované napätie (VOLT). Hodnota je obmedzená na 0–120 V pre model 6655A."), row, 2); row += 1

        self.current_spin = QtWidgets.QDoubleSpinBox(); self.current_spin.setRange(0, MAX_CURR); self.current_spin.setValue(4.0); self.current_spin.setDecimals(3); self.current_spin.setSuffix(" A")
        grid.addWidget(QtWidgets.QLabel("Current limit:"), row, 0)
        grid.addWidget(self.current_spin, row, 1)
        grid.addWidget(help_button("Prúdový limit (CURR). Ovláda prechod CV/CC; max 4 A pre 6655A."), row, 2); row += 1

        self.sample_rate_spin = QtWidgets.QDoubleSpinBox(); self.sample_rate_spin.setRange(0.1, 100); self.sample_rate_spin.setValue(5.0); self.sample_rate_spin.setDecimals(2); self.sample_rate_spin.setSuffix(" Hz")
        grid.addWidget(QtWidgets.QLabel("Sample rate:"), row, 0)
        grid.addWidget(self.sample_rate_spin, row, 1)
        grid.addWidget(help_button("Frekvencia čítania MEAS:VOLT?/MEAS:CURR? počas merania."), row, 2); row += 1

        self.duration_spin = QtWidgets.QDoubleSpinBox(); self.duration_spin.setRange(0.1, 1e6); self.duration_spin.setValue(60.0); self.duration_spin.setDecimals(1); self.duration_spin.setSuffix(" s")
        grid.addWidget(QtWidgets.QLabel("Duration:"), row, 0)
        grid.addWidget(self.duration_spin, row, 1)
        grid.addWidget(help_button("Dĺžka merania. Počas tohto času sa vzorkuje a loguje do CSV."), row, 2); row += 1

        self.ramp_check = QtWidgets.QCheckBox("Ramp to setpoint"); self.ramp_check.setChecked(True)
        grid.addWidget(self.ramp_check, row, 0, 1, 2)
        grid.addWidget(help_button("Pozvoľné dobehnutie na setpoint cez malé kroky, aby sa predišlo špičkám."), row, 2); row += 1

        self.ramp_step_spin = QtWidgets.QDoubleSpinBox(); self.ramp_step_spin.setRange(0.01, 10); self.ramp_step_spin.setValue(0.2); self.ramp_step_spin.setDecimals(2); self.ramp_step_spin.setSuffix(" V")
        grid.addWidget(QtWidgets.QLabel("Ramp step:"), row, 0)
        grid.addWidget(self.ramp_step_spin, row, 1)
        grid.addWidget(help_button("Veľkosť kroku pri rampovaní napätia."), row, 2); row += 1

        self.ramp_delay_spin = QtWidgets.QDoubleSpinBox(); self.ramp_delay_spin.setRange(0.0, 10); self.ramp_delay_spin.setValue(0.05); self.ramp_delay_spin.setDecimals(3); self.ramp_delay_spin.setSuffix(" s")
        grid.addWidget(QtWidgets.QLabel("Ramp delay:"), row, 0)
        grid.addWidget(self.ramp_delay_spin, row, 1)
        grid.addWidget(help_button("Čas medzi krokmi rampy napätia."), row, 2); row += 1

        self.output_on_check = QtWidgets.QCheckBox("Turn output ON during run"); self.output_on_check.setChecked(True)
        grid.addWidget(self.output_on_check, row, 0, 1, 2)
        grid.addWidget(help_button("Pred štartom zapne OUTP ON; po meraní môže byť vypnuté podľa voľby nižšie."), row, 2); row += 1

        self.output_off_after_check = QtWidgets.QCheckBox("Turn output OFF after run"); self.output_off_after_check.setChecked(True)
        grid.addWidget(self.output_off_after_check, row, 0, 1, 2)
        grid.addWidget(help_button("Po skončení merania odošle OUTP OFF."), row, 2); row += 1

        self.autorec_check = QtWidgets.QCheckBox("Auto reconnect on errors"); self.autorec_check.setChecked(True)
        grid.addWidget(self.autorec_check, row, 0, 1, 2)
        grid.addWidget(help_button("Pri dočasnom výpadku spojenia sa pokúsi znova pripojiť (3 pokusy)."), row, 2); row += 1

        self.rampdown_check = QtWidgets.QCheckBox("Safety ramp-down on Stop"); self.rampdown_check.setChecked(True)
        grid.addWidget(self.rampdown_check, row, 0, 1, 2)
        grid.addWidget(help_button("Pri Stop sa napätie plynule zníži na 0 V."), row, 2); row += 1

        m_layout.addLayout(grid)

        # --- Device Display (preview) ---
        disp_group = QtWidgets.QGroupBox("Device Display (preview)")
        dlay = QtWidgets.QVBoxLayout(disp_group)
        row1 = QtWidgets.QHBoxLayout()
        self.lcdV = QtWidgets.QLCDNumber(); self.lcdV.setDigitCount(7); self.lcdV.setSegmentStyle(QtWidgets.QLCDNumber.Flat); self.lcdV.display(0.0)
        self.lcdI = QtWidgets.QLCDNumber(); self.lcdI.setDigitCount(7); self.lcdI.setSegmentStyle(QtWidgets.QLCDNumber.Flat); self.lcdI.display(0.0)
        vcol = QtWidgets.QVBoxLayout(); vcol.addWidget(QtWidgets.QLabel("Voltage (V)")); vcol.addWidget(self.lcdV)
        icol = QtWidgets.QVBoxLayout(); icol.addWidget(QtWidgets.QLabel("Current (A)")); icol.addWidget(self.lcdI)
        row1.addLayout(vcol); row1.addSpacing(20); row1.addLayout(icol); row1.addStretch(1)
        dlay.addLayout(row1)
        row2 = QtWidgets.QHBoxLayout()
        row2.addWidget(QtWidgets.QLabel("OUT")); self.disp_led_out = led(); row2.addWidget(self.disp_led_out)
        row2.addSpacing(12); row2.addWidget(QtWidgets.QLabel("CV")); self.disp_led_cv = led(); row2.addWidget(self.disp_led_cv)
        row2.addSpacing(6); row2.addWidget(QtWidgets.QLabel("CC")); self.disp_led_cc = led(); row2.addWidget(self.disp_led_cc)
        row2.addSpacing(12); row2.addWidget(QtWidgets.QLabel("OVP")); self.disp_led_ovp = led(); row2.addWidget(self.disp_led_ovp)
        row2.addSpacing(6); row2.addWidget(QtWidgets.QLabel("OCP")); self.disp_led_ocp = led(); row2.addWidget(self.disp_led_ocp)
        row2.addStretch(1)
        dlay.addLayout(row2)
        m_layout.addWidget(disp_group)

        # Buttons + LEDs + Stats row
        top_row = QtWidgets.QHBoxLayout()
        self.test_btn = QtWidgets.QPushButton("Test connection")
        self.on_btn = QtWidgets.QPushButton("Output ON")
        self.off_btn = QtWidgets.QPushButton("Output OFF")
        self.start_btn = QtWidgets.QPushButton("Start")
        self.stop_btn = QtWidgets.QPushButton("Stop"); self.stop_btn.setEnabled(False)
        self.export_btn = QtWidgets.QPushButton("Open CSV folder")
        self.snap_btn = QtWidgets.QPushButton("Save Plot PNG")

        # Indicators
        self.led_cv = led(); self.led_cc = led(color_off="#555"); self.led_ovp = led(color_off="#555"); self.led_ocp = led(color_off="#555")
        lab_cv = QtWidgets.QLabel("CV"); lab_cc = QtWidgets.QLabel("CC"); lab_ovp = QtWidgets.QLabel("OVP"); lab_ocp = QtWidgets.QLabel("OCP")
        for lab in (lab_cv, lab_cc, lab_ovp, lab_ocp):
            lab.setStyleSheet("QLabel{font-size:11px;}")

        # Stats
        self.stat_v = QtWidgets.QLabel("V: —  min —  avg —  max —")
        self.stat_i = QtWidgets.QLabel("I: —  min —  avg —  max —")
        self.stat_p = QtWidgets.QLabel("P: —  min —  avg —  max —")

        top_row.addWidget(self.test_btn); top_row.addStretch(1)
        top_row.addWidget(self.on_btn); top_row.addWidget(self.off_btn); top_row.addStretch(1)
        top_row.addWidget(self.start_btn); top_row.addWidget(self.stop_btn); top_row.addStretch(1)
        top_row.addWidget(QtWidgets.QLabel("Mode:")); top_row.addWidget(self.led_cv); top_row.addWidget(lab_cv)
        top_row.addSpacing(6); top_row.addWidget(self.led_cc); top_row.addWidget(lab_cc)
        top_row.addSpacing(12); top_row.addWidget(self.led_ovp); top_row.addWidget(lab_ovp)
        top_row.addSpacing(6); top_row.addWidget(self.led_ocp); top_row.addWidget(lab_ocp)
        top_row.addStretch(2)
        top_row.addWidget(self.stat_v); top_row.addSpacing(8); top_row.addWidget(self.stat_i); top_row.addSpacing(8); top_row.addWidget(self.stat_p)
        top_row.addStretch(2)
        top_row.addWidget(self.snap_btn); top_row.addWidget(self.export_btn)
        m_layout.addLayout(top_row)

        # Plot with dual axes
        plot_container = QtWidgets.QWidget()
        plot_layout = QtWidgets.QHBoxLayout(plot_container)
        self.plot = pg.PlotWidget()
        plot_layout.addWidget(self.plot)
        self.legend = self.plot.addLegend()
        self.plot.setLabel('bottom', 'Time', units='s')
        self.plot.setLabel('left', 'Voltage / Power')
        self.right_axis = pg.ViewBox()
        self.plot.showAxis('right')
        self.plot.getAxis('right').setLabel('Current', units='A')
        self.plot.getAxis('right').linkToView(self.right_axis)
        self.right_axis.setXLink(self.plot)
        self.plot.scene().addItem(self.right_axis)
        def updateViews():
            self.right_axis.setGeometry(self.plot.getViewBox().sceneBoundingRect())
            self.right_axis.linkedViewChanged(self.plot.getViewBox(), self.right_axis.XAxis)
        self.plot.getViewBox().sigResized.connect(updateViews)
        QtCore.QTimer.singleShot(0, updateViews)

        self.curve_v = self.plot.plot(pen=pg.mkPen(width=2), name="Voltage (V)")
        self.curve_p = self.plot.plot(pen=pg.mkPen(style=QtCore.Qt.DashLine, width=2), name="Power (W)")
        self.curve_i = pg.PlotCurveItem(pen=pg.mkPen(width=2), name="Current (A)")
        self.right_axis.addItem(self.curve_i)
        # Add the right-axis curve to the main legend explicitly
        try:
            self.legend.addItem(self.curve_i, "Current (A)")
        except Exception:
            pass
        toggles = QtWidgets.QHBoxLayout()
        self.voltage_check = QtWidgets.QCheckBox("Show Voltage (V)"); self.voltage_check.setChecked(True); self.voltage_check.setToolTip("Zobraziť/skryť napätie.")
        self.current_check = QtWidgets.QCheckBox("Show Current (A)"); self.current_check.setChecked(True); self.current_check.setToolTip("Zobraziť/skryť prúd.")
        self.power_check = QtWidgets.QCheckBox("Show Power (W)"); self.power_check.setChecked(True); self.power_check.setToolTip("Zobraziť/skryť výkon P=V×I.")
        toggles.addStretch(1); toggles.addWidget(self.voltage_check); toggles.addWidget(self.current_check); toggles.addWidget(self.power_check)
        m_layout.addWidget(plot_container, 1)
        m_layout.addLayout(toggles)

        # Log panel
        self.log_box = QtWidgets.QPlainTextEdit(); self.log_box.setReadOnly(True); self.log_box.setMaximumBlockCount(5000)
        self.log_box.setPlaceholderText("Log output...")
        m_layout.addWidget(self.log_box)

        # ===== Direct Control TAB =====
        self.ctrl_tab = QtWidgets.QWidget()
        tabs.addTab(self.ctrl_tab, "Direct Control")
        c_layout = QtWidgets.QVBoxLayout(self.ctrl_tab)

        c_banner = QtWidgets.QLabel(f"Direct control for {MODEL_NAME} (limits: 0–{MAX_VOLT} V, 0–{MAX_CURR} A)")
        c_banner.setStyleSheet("QLabel{font-weight:600; padding:6px;}")
        c_layout.addWidget(c_banner)

        c_grid = QtWidgets.QGridLayout()
        r = 0
        self.dc_resource = QtWidgets.QLineEdit("GPIB0::1::INSTR")
        c_grid.addWidget(QtWidgets.QLabel("VISA resource:"), r, 0); c_grid.addWidget(self.dc_resource, r, 1)
        c_grid.addWidget(help_button("Identifikátor prístroja pre priame ovládanie bez logovania."), r, 2); r += 1

        self.dc_backend = QtWidgets.QComboBox(); self.dc_backend.addItems(["VISA default", "@py (pyvisa-py)"])
        c_grid.addWidget(QtWidgets.QLabel("Backend:"), r, 0); c_grid.addWidget(self.dc_backend, r, 1)
        c_grid.addWidget(help_button("Backend pre Direct Control kartu."), r, 2); r += 1

        self.dc_voltage = QtWidgets.QDoubleSpinBox(); self.dc_voltage.setRange(0, MAX_VOLT); self.dc_voltage.setValue(12.0); self.dc_voltage.setDecimals(3); self.dc_voltage.setSuffix(" V")
        c_grid.addWidget(QtWidgets.QLabel("Voltage:"), r, 0); c_grid.addWidget(self.dc_voltage, r, 1)
        c_grid.addWidget(help_button("Okamžitý zápis VOLT (s rampou podľa voľby)."), r, 2); r += 1

        self.dc_current = QtWidgets.QDoubleSpinBox(); self.dc_current.setRange(0, MAX_CURR); self.dc_current.setValue(4.0); self.dc_current.setDecimals(3); self.dc_current.setSuffix(" A")
        c_grid.addWidget(QtWidgets.QLabel("Current limit:"), r, 0); c_grid.addWidget(self.dc_current, r, 1)
        c_grid.addWidget(help_button("Okamžitý zápis CURR (limit)."), r, 2); r += 1

        self.dc_ramp = QtWidgets.QCheckBox("Ramp voltage"); self.dc_ramp.setChecked(True)
        c_grid.addWidget(self.dc_ramp, r, 0, 1, 2); c_grid.addWidget(help_button("Rýchle nastavenie VOLT s pozvoľnou rampou."), r, 2); r += 1
        self.dc_step = QtWidgets.QDoubleSpinBox(); self.dc_step.setRange(0.01, 10); self.dc_step.setValue(0.2); self.dc_step.setDecimals(2); self.dc_step.setSuffix(" V")
        c_grid.addWidget(QtWidgets.QLabel("Ramp step:"), r, 0); c_grid.addWidget(self.dc_step, r, 1); c_grid.addWidget(help_button("Krok rampy (V)."), r, 2); r += 1
        self.dc_delay = QtWidgets.QDoubleSpinBox(); self.dc_delay.setRange(0.0, 10); self.dc_delay.setValue(0.05); self.dc_delay.setDecimals(3); self.dc_delay.setSuffix(" s")
        c_grid.addWidget(QtWidgets.QLabel("Ramp delay:"), r, 0); c_grid.addWidget(self.dc_delay, r, 1); c_grid.addWidget(help_button("Medzikroková pauza (s)."), r, 2); r += 1
        c_layout.addLayout(c_grid)

        c_btns = QtWidgets.QHBoxLayout()
        self.dc_test = QtWidgets.QPushButton("Test"); self.dc_test.setToolTip("Skúška *IDN? / VOLT?")
        self.dc_apply = QtWidgets.QPushButton("Apply VOLT/CURR"); self.dc_apply.setToolTip("Zapíše CURR a VOLT (s rampou podľa nastavenia).")
        self.dc_on = QtWidgets.QPushButton("Output ON"); self.dc_on.setToolTip("OUTP ON")
        self.dc_off = QtWidgets.QPushButton("Output OFF"); self.dc_off.setToolTip("OUTP OFF")
        self.dc_read = QtWidgets.QPushButton("Readback V/I"); self.dc_read.setToolTip("MEAS:VOLT?, MEAS:CURR?")
        c_btns.addWidget(self.dc_test); c_btns.addStretch(1); c_btns.addWidget(self.dc_apply)
        c_btns.addStretch(1); c_btns.addWidget(self.dc_on); c_btns.addWidget(self.dc_off); c_btns.addStretch(1); c_btns.addWidget(self.dc_read)
        c_layout.addLayout(c_btns)

        self.dc_log = QtWidgets.QPlainTextEdit(); self.dc_log.setReadOnly(True); self.dc_log.setMaximumBlockCount(3000)
        c_layout.addWidget(self.dc_log)

        # ===== Profile TAB =====
        prof_tab = QtWidgets.QWidget()
        tabs.addTab(prof_tab, "Profile")
        p_layout = QtWidgets.QVBoxLayout(prof_tab)

        p_top = QtWidgets.QHBoxLayout()
        self.p_resource = QtWidgets.QLineEdit("GPIB0::1::INSTR")
        self.p_backend = QtWidgets.QComboBox(); self.p_backend.addItems(["VISA default", "@py (pyvisa-py)"])
        self.p_samplerate = QtWidgets.QDoubleSpinBox(); self.p_samplerate.setRange(0.1, 100); self.p_samplerate.setValue(5.0); self.p_samplerate.setDecimals(2); self.p_samplerate.setSuffix(" Hz")
        self.p_off_after = QtWidgets.QCheckBox("OUTP OFF after"); self.p_off_after.setChecked(True)
        self.p_rampdown = QtWidgets.QCheckBox("Ramp-down at end"); self.p_rampdown.setChecked(True)
        p_top.addWidget(QtWidgets.QLabel("Resource:")); p_top.addWidget(self.p_resource, 1); p_top.addWidget(self.p_backend); p_top.addSpacing(10)
        p_top.addWidget(QtWidgets.QLabel("Sample rate:")); p_top.addWidget(self.p_samplerate); p_top.addSpacing(10)
        p_top.addWidget(self.p_off_after); p_top.addWidget(self.p_rampdown); p_layout.addLayout(p_top)

        self.p_table = QtWidgets.QTableWidget(0, 5)
        self.p_table.setHorizontalHeaderLabels(["V (0-120)", "I (0-4)", "Duration (s)", "Ramp step (V)", "Ramp delay (s)"])
        self.p_table.horizontalHeader().setStretchLastSection(True)
        p_layout.addWidget(self.p_table, 1)
        p_btns = QtWidgets.QHBoxLayout()
        self.p_add = QtWidgets.QPushButton("Add step"); self.p_del = QtWidgets.QPushButton("Delete step"); self.p_clear = QtWidgets.QPushButton("Clear")
        self.p_run = QtWidgets.QPushButton("Run profile"); self.p_stop = QtWidgets.QPushButton("Stop"); self.p_stop.setEnabled(False)
        p_btns.addWidget(self.p_add); p_btns.addWidget(self.p_del); p_btns.addWidget(self.p_clear); p_btns.addStretch(1); p_btns.addWidget(self.p_run); p_btns.addWidget(self.p_stop)
        p_layout.addLayout(p_btns)

        # ===== Load TAB =====
        load_tab = QtWidgets.QWidget()
        tabs.addTab(load_tab, "Load")
        l_layout = QtWidgets.QVBoxLayout(load_tab)
        info = QtWidgets.QLabel(
            "<b>Electronic load mode:</b> HP 6655A je <b>single-quadrant</b> zdroj – nie je to 2Q/4Q zdroj ani "
            "programovateľný elektronický záťažový prístroj. Má <i>downprogrammer</i> (aktívne sťahovanie výstupu), "
            "ktorý zhruba do ~20% menovitého prúdu dokáže <b>sťahovať</b> napätie pri programovaní na nižšiu úroveň, "
            "no nie je to CC/CR záťaž proti cudziemu zdroju. Použi samostatnú elektronickú záťaž, ak potrebuješ skutočný load."
        )
        info.setWordWrap(True); l_layout.addWidget(info)
        self.discharge_btn = QtWidgets.QPushButton("Discharge to 0 V (ramp)")
        self.discharge_btn.setToolTip("Bezpečne zníži VOLT na 0 V pomocou rampy; vhodné na vybitie kapacity pripojenej na výstupe tohto zdroja.")
        l_layout.addWidget(self.discharge_btn)
        self.load_log = QtWidgets.QPlainTextEdit(); self.load_log.setReadOnly(True); l_layout.addWidget(self.load_log, 1)

        # ===== Status bar =====
        self.status_bar = QtWidgets.QStatusBar(); self.setStatusBar(self.status_bar)

        # Runtime buffers
        self.t_data, self.v_data, self.i_data, self.p_data = [], [], [], []
        self._reset_stats()
        self.csv_path = None
        self.csv_file = None
        self.csv_writer = None

    # ===== Signal wiring =====
    def _connect_signals(self):
        # Measure
        self.test_btn.clicked.connect(self.test_connection)
        self.start_btn.clicked.connect(self.start_run)
        self.stop_btn.clicked.connect(self.stop_run)
        self.export_btn.clicked.connect(self.open_csv_folder)
        self.power_check.toggled.connect(self.curve_p.setVisible)
        self.voltage_check.toggled.connect(self.curve_v.setVisible)
        self.current_check.toggled.connect(self.curve_i.setVisible)
        self.on_btn.clicked.connect(self.output_on)
        self.off_btn.clicked.connect(self.output_off)
        self.snap_btn.clicked.connect(self.save_plot_png)

        # Direct Control
        self.dc_test.clicked.connect(self.dc_test_conn)
        self.dc_apply.clicked.connect(self.dc_apply_settings)
        self.dc_on.clicked.connect(lambda: self.dc_output(True))
        self.dc_off.clicked.connect(lambda: self.dc_output(False))
        self.dc_read.clicked.connect(self.dc_readback)

        # Profile
        self.p_add.clicked.connect(self.p_add_row)
        self.p_del.clicked.connect(self.p_del_row)
        self.p_clear.clicked.connect(self.p_clear_all)
        self.p_run.clicked.connect(self.p_run_profile)
        self.p_stop.clicked.connect(self.p_stop_profile)

        # Load
        self.discharge_btn.clicked.connect(self.discharge_now)

        # Presets (from v12)
        # These are in Measure tab; keep same handlers
        # (defined later in code to avoid duplication)
        # Presets UI added in previous version omitted here for brevity of v13.
        # To keep file length focused, we rely on last_settings instead.


    def _preview_poll(self):
        # If a run is active, on_data keeps preview fresh
        if (self.worker and self.worker.isRunning()) or (self.profile_worker and self.profile_worker.isRunning()):
            return
        try:
            res = self.resource_edit.text().strip()
            be = "" if self.backend_combo.currentIndex()==0 else "@py"
            if not res:
                return
            sess = VisaSession(res, be); h = sess.open()
            try:
                try:
                    v = float(h.query("MEAS:VOLT?"))
                except Exception:
                    v = float(h.query("VOLT?"))
                try:
                    i = float(h.query("MEAS:CURR?"))
                except Exception:
                    i = float(h.query("CURR?"))
                self._update_preview(v, i)
            except Exception:
                pass
            try:
                outp = h.query("OUTP?").strip(); self.on_outp_state(outp in ("1","ON","on"))
            except Exception:
                pass
            try:
                oper = int(float(h.query("STAT:OPER:COND?"))); ques = int(float(h.query("STAT:QUES:COND?")))
                self._set_preview_stat(oper, ques)
            except Exception:
                pass
            sess.close()
        except Exception:
            pass

    # ===== Shortcuts =====
    def _install_shortcuts(self):
        QtWidgets.QShortcut(QtGui.QKeySequence("F5"), self, activated=self.test_connection)
        QtWidgets.QShortcut(QtGui.QKeySequence("Space"), self, activated=self._space_toggle)
        QtWidgets.QShortcut(QtGui.QKeySequence("Ctrl+S"), self, activated=self._save_last_settings)
        QtWidgets.QShortcut(QtGui.QKeySequence("Ctrl+O"), self, activated=self.open_csv_folder)
        QtWidgets.QShortcut(QtGui.QKeySequence("F9"), self, activated=self.output_on)
        QtWidgets.QShortcut(QtGui.QKeySequence("F10"), self, activated=self.output_off)

    def _space_toggle(self):
        if self.stop_btn.isEnabled(): self.stop_run()
        else: self.start_run()

    # ===== Settings =====
    def _load_last_settings(self):
        try:
            if os.path.exists(SETTINGS_PATH):
                with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                    s = json.load(f)
                self.resource_edit.setText(s.get("resource", self.resource_edit.text()))
                self.backend_combo.setCurrentIndex(0 if s.get("backend","")=="" else 1)
                self.voltage_spin.setValue(clamp(s.get("voltage", self.voltage_spin.value()), 0.0, MAX_VOLT))
                self.current_spin.setValue(clamp(s.get("current", self.current_spin.value()), 0.0, MAX_CURR))
                self.sample_rate_spin.setValue(s.get("sample_rate", self.sample_rate_spin.value()))
                self.duration_spin.setValue(s.get("duration", self.duration_spin.value()))
                self.ramp_check.setChecked(bool(s.get("ramp", True)))
                self.ramp_step_spin.setValue(s.get("ramp_step", self.ramp_step_spin.value()))
                self.ramp_delay_spin.setValue(s.get("ramp_delay", self.ramp_delay_spin.value()))
                self.output_on_check.setChecked(bool(s.get("out_on", True)))
                self.output_off_after_check.setChecked(bool(s.get("out_off_after", True)))
                self.autorec_check.setChecked(bool(s.get("auto_rec", True)))
                self.rampdown_check.setChecked(bool(s.get("ramp_down", True)))
                # Copy to Direct/Profile tabs
                self.dc_resource.setText(self.resource_edit.text())
                self.dc_backend.setCurrentIndex(self.backend_combo.currentIndex())
                self.dc_voltage.setValue(self.voltage_spin.value())
                self.dc_current.setValue(self.current_spin.value())
                self.p_resource.setText(self.resource_edit.text())
                self.p_backend.setCurrentIndex(self.backend_combo.currentIndex())
            else:
                # No settings yet: mirror to other tabs
                self.dc_resource.setText(self.resource_edit.text())
                self.dc_backend.setCurrentIndex(self.backend_combo.currentIndex())
                self.dc_voltage.setValue(self.voltage_spin.value())
                self.dc_current.setValue(self.current_spin.value())
                self.p_resource.setText(self.resource_edit.text())
                self.p_backend.setCurrentIndex(self.backend_combo.currentIndex())
        except Exception:
            pass

    def _save_last_settings(self):
        try:
            s = {
                "resource": self.resource_edit.text().strip(),
                "backend": "" if self.backend_combo.currentIndex()==0 else "@py",
                "voltage": float(self.voltage_spin.value()),
                "current": float(self.current_spin.value()),
                "sample_rate": float(self.sample_rate_spin.value()),
                "duration": float(self.duration_spin.value()),
                "ramp": bool(self.ramp_check.isChecked()),
                "ramp_step": float(self.ramp_step_spin.value()),
                "ramp_delay": float(self.ramp_delay_spin.value()),
                "out_on": bool(self.output_on_check.isChecked()),
                "out_off_after": bool(self.output_off_after_check.isChecked()),
                "auto_rec": bool(self.autorec_check.isChecked()),
                "ramp_down": bool(self.rampdown_check.isChecked()),
            }
            with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
                json.dump(s, f, indent=2)
            self.status_bar.showMessage("Settings saved.", 2000)
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Save settings failed", str(e))

    # ===== CSV & plot helpers =====
    def _csv_open(self, prefix="HP6655A"):
        ts = datetime.now().strftime(f"{prefix}_%Y%m%d_%H%M%S.csv")
        self.csv_path = os.path.join(LOG_DIR, ts)
        self.csv_file = open(self.csv_path, 'w', newline='')
        self.csv_writer = csv.writer(self.csv_file)
        self.csv_writer.writerow(["timestamp", "t_s", "voltage_V", "current_A", "power_W"])

    def _csv_close(self):
        try:
            if self.csv_file:
                self.csv_file.flush(); self.csv_file.close()
        except Exception:
            pass
        self.csv_file = None; self.csv_writer = None; self.csv_path = None

    def open_csv_folder(self):
        try:
            if sys.platform.startswith("win"):
                os.startfile(LOG_DIR)  # type: ignore[attr-defined]
            else:
                QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(LOG_DIR))
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Open folder failed", f"Could not open folder:\n{LOG_DIR}\n\n{e}")

    def save_plot_png(self):
        try:
            pm = self.plot.grab()
            fn = os.path.join(LOG_DIR, datetime.now().strftime("HP6655A_plot_%Y%m%d_%H%M%S.png"))
            pm.save(fn)
            self.status_bar.showMessage(f"Saved plot -> {fn}", 3000)
            self.append_log(f"Saved plot: {fn}")
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Save PNG failed", str(e))

    # ===== Stats =====
    def _reset_stats(self):
        self._v_min = float('inf'); self._v_sum = 0.0; self._v_max = float('-inf'); self._v_n = 0
        self._i_min = float('inf'); self._i_sum = 0.0; self._i_max = float('-inf'); self._i_n = 0
        self._p_min = float('inf'); self._p_sum = 0.0; self._p_max = float('-inf'); self._p_n = 0
        self.stat_v.setText("V: —  min —  avg —  max —")
        self.stat_i.setText("I: —  min —  avg —  max —")
        self.stat_p.setText("P: —  min —  avg —  max —")

    def _upd_stats(self, v, i, p):
        if np.isfinite(v):
            self._v_min = min(self._v_min, v); self._v_max = max(self._v_max, v); self._v_sum += v; self._v_n += 1
        if np.isfinite(i):
            self._i_min = min(self._i_min, i); self._i_max = max(self._i_max, i); self._i_sum += i; self._i_n += 1
        if np.isfinite(p):
            self._p_min = min(self._p_min, p); self._p_max = max(self._p_max, p); self._p_sum += p; self._p_n += 1
        vavg = (self._v_sum/self._v_n) if self._v_n else float('nan')
        iavg = (self._i_sum/self._i_n) if self._i_n else float('nan')
        pavg = (self._p_sum/self._p_n) if self._p_n else float('nan')
        self.stat_v.setText(f"V: min {self._v_min:.4g}  avg {vavg:.4g}  max {self._v_max:.4g}" if self._v_n else "V: —  min —  avg —  max —")
        self.stat_i.setText(f"I: min {self._i_min:.4g}  avg {iavg:.4g}  max {self._i_max:.4g}" if self._i_n else "I: —  min —  avg —  max —")
        self.stat_p.setText(f"P: min {self._p_min:.4g}  avg {pavg:.4g}  max {self._p_max:.4g}" if self._p_n else "P: —  min —  avg —  max —")

    # ===== Logging helpers =====
    def append_log(self, text):
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_box.appendPlainText(f"[{ts}] {text}")

    def p_append(self, text):
        ts = datetime.now().strftime("%H:%M:%S")
        self.dc_log.appendPlainText(f"[{ts}] {text}")

    def load_append(self, text):
        ts = datetime.now().strftime("%H:%M:%S")
        self.load_log.appendPlainText(f"[{ts}] {text}")

    # ===== Global VISA actions =====
    def test_connection(self):
        resource = self.resource_edit.text().strip()
        backend = "" if self.backend_combo.currentIndex() == 0 else "@py"
        if not resource:
            QtWidgets.QMessageBox.warning(self, "Resource missing", "Please enter a VISA resource, e.g. GPIB0::1::INSTR")
            return
        try:
            self.append_log(f"Testing connection to {resource} (backend={backend or 'default'})")
            session = VisaSession(resource, backend)
            h = session.open()
            try:
                idn = h.query("*IDN?").strip()
                QtWidgets.QMessageBox.information(self, "Connection OK", f"*IDN? → {idn}")
                self.append_log(f"*IDN? = {idn}")
            except Exception as e:
                try:
                    v = h.query("VOLT?").strip()
                    QtWidgets.QMessageBox.information(self, "Connection OK (fallback)", f"*IDN? failed ({e})\nVOLT? → {v}")
                    self.append_log(f"*IDN? failed: {e}; VOLT? = {v}")
                except Exception as e2:
                    try:
                        res = session.rm.list_resources()
                    except Exception:
                        res = "n/a"
                    QtWidgets.QMessageBox.critical(self, "Connection FAILED", f"Cannot communicate with device.\n{e2}\n\nAvailable resources: {res}")
                    self.append_log(f"Connection FAILED: {e2}; Available resources: {res}")
            finally:
                session.close()
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Backend/Resource error", str(e))
            self.append_log(f"Backend/Resource error: {e}")

    def output_on(self):
        try:
            v = clamp(self.voltage_spin.value(), 0.0, MAX_VOLT)
            i = clamp(self.current_spin.value(), 0.0, MAX_CURR)
            session = VisaSession(self.resource_edit.text().strip(), "" if self.backend_combo.currentIndex()==0 else "@py")
            h = session.open()
            h.write(f"CURR {i}")
            h.write(f"VOLT {v}")
            h.write("OUTP ON")
            session.close()
            self.append_log(f"Output ON (V={v} V, I={i} A)")
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Output ON failed", str(e))

    def output_off(self):
        try:
            session = VisaSession(self.resource_edit.text().strip(), "" if self.backend_combo.currentIndex()==0 else "@py")
            h = session.open()
            h.write("OUTP OFF")
            session.close()
            self.append_log("Output OFF")
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Output OFF failed", str(e))

    # ===== Measure tab actions =====
    def start_run(self):
        # clamp & open CSV
        v_req = self.voltage_spin.value()
        i_req = self.current_spin.value()
        v = clamp(v_req, 0.0, MAX_VOLT)
        i = clamp(i_req, 0.0, MAX_CURR)
        if v != v_req or i != i_req:
            QtWidgets.QMessageBox.warning(self, "Clamped to model limits",
                                          f"Requested V/I ({v_req} V, {i_req} A) exceeds {MAX_VOLT} V / {MAX_CURR} A.\n"
                                          f"Using {v} V / {i} A.")
        self.voltage_spin.setValue(v); self.current_spin.setValue(i)

        self.t_data.clear(); self.v_data.clear(); self.i_data.clear(); self.p_data.clear()
        self.curve_v.setData([], []); self.curve_i.setData([], []); self.curve_p.setData([], [])
        self._reset_stats()
        self.curve_v.setVisible(self.voltage_check.isChecked())
        self.curve_i.setVisible(self.current_check.isChecked())
        self.curve_p.setVisible(self.power_check.isChecked())

        try:
            self._csv_open("HP6655A_meas")
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "CSV error", f"Cannot open CSV:\n{e}")
            return

        resource = self.resource_edit.text().strip()
        backend = "" if self.backend_combo.currentIndex() == 0 else "@py"
        sample_rate = self.sample_rate_spin.value()
        duration = self.duration_spin.value()
        ramp_enable = self.ramp_check.isChecked()
        ramp_step = self.ramp_step_spin.value()
        ramp_delay = self.ramp_delay_spin.value()
        output_on = self.output_on_check.isChecked()
        output_off_after = self.output_off_after_check.isChecked()
        auto_reconnect = self.autorec_check.isChecked()
        safety_rampdown = self.rampdown_check.isChecked()

        self.worker = InstrumentThread(resource, backend, sample_rate, duration, v, i,
                                       ramp_enable, ramp_step, ramp_delay, output_on, output_off_after,
                                       auto_reconnect, safety_rampdown)
        self.worker.data.connect(self.on_data)
        self.worker.status_text.connect(self.on_status_text)
        self.worker.log.connect(self.append_log)
        self.worker.finished_clean.connect(self.on_finished)
        self.worker.stat_bits.connect(self.on_stat_bits)
        self.worker.outp_state.connect(self.on_outp_state)
        self.worker.start()
        self.start_btn.setEnabled(False); self.stop_btn.setEnabled(True)
        self.status_bar.showMessage("Running...")
        self.append_log("Started run.")

    def stop_run(self):
        if hasattr(self, "worker") and self.worker:
            self.worker.stop()
            self.append_log("Stop requested by user.")

    @QtCore.pyqtSlot(float, float, float, float)
    def on_data(self, t, v, i, p):
        self.t_data.append(t); self.v_data.append(v); self.i_data.append(i); self.p_data.append(p)
        self.curve_v.setData(self.t_data, self.v_data)
        self.curve_i.setData(self.t_data, self.i_data)
        if self.power_check.isChecked():
            self.curve_p.setData(self.t_data, self.p_data)
        self._upd_stats(v, i, p)
        self._update_preview(v, i)
        if self.csv_writer:
            self.csv_writer.writerow([datetime.now().isoformat(), f"{t:.6f}", f"{v:.6f}", f"{i:.6f}", f"{p:.6f}"])

    @QtCore.pyqtSlot(str)
    def on_status_text(self, msg):
        self.status_bar.showMessage(msg, 5000)
        self.append_log(msg)


    # ===== Preview display helpers =====
    def _update_preview(self, v=None, i=None):
        try:
            if v is not None and np.isfinite(v): self.lcdV.display(float(v))
        except Exception: pass
        try:
            if i is not None and np.isfinite(i): self.lcdI.display(float(i))
        except Exception: pass

    def on_outp_state(self, on: bool):
        set_led(self.disp_led_out, bool(on), "#2ecc71", "#555")

    def _set_preview_stat(self, oper, ques):
        cv = bool(oper & (1<<8)); cc = bool(oper & (1<<10))
        ov = bool(ques & (1<<0)); oc = bool(ques & (1<<1))
        set_led(self.disp_led_cv, cv, "#27ae60")
        set_led(self.disp_led_cc, cc, "#2980b9")
        set_led(self.disp_led_ovp, ov, "#e74c3c")
        set_led(self.disp_led_ocp, oc, "#e67e22")

    def on_finished(self):
        self.start_btn.setEnabled(True); self.stop_btn.setEnabled(False)
        self.status_bar.showMessage("Finished.", 3000)
        self.append_log("Finished.")
        self._csv_close()
        self._save_last_settings()

    def on_stat_bits(self, oper, ques):
        # Heuristic decode
        cv = bool(oper & (1<<8))
        cc = bool(oper & (1<<10))
        ov = bool(ques & (1<<0))   # OV
        oc = bool(ques & (1<<1))   # OC
        set_led(self.led_cv, cv, "#27ae60")
        set_led(self.led_cc, cc, "#2980b9")
        set_led(self.led_ovp, ov, "#e74c3c")
        set_led(self.led_ocp, oc, "#e67e22")
        self._set_preview_stat(oper, ques)

    # ===== Direct Control actions =====
    def dc_append(self, msg):
        ts = datetime.now().strftime("%H:%M:%S")
        self.dc_log.appendPlainText(f"[{ts}] {msg}")

    def dc_session(self):
        res = self.dc_resource.text().strip()
        be = "" if self.dc_backend.currentIndex() == 0 else "@py"
        return VisaSession(res, be)

    def dc_test_conn(self):
        try:
            s = self.dc_session(); h = s.open()
            try:
                idn = h.query("*IDN?").strip()
                QtWidgets.QMessageBox.information(self, "Direct: OK", f"*IDN? → {idn}")
                self.dc_append(f"*IDN? = {idn}")
            except Exception as e:
                try:
                    v = h.query("VOLT?").strip()
                    QtWidgets.QMessageBox.information(self, "Direct: OK (fallback)", f"*IDN? failed ({e})\nVOLT? → {v}")
                    self.dc_append(f"*IDN? failed: {e}; VOLT? = {v}")
                except Exception as e2:
                    QtWidgets.QMessageBox.critical(self, "Direct: FAILED", str(e2))
                    self.dc_append(f"FAILED: {e2}")
            finally:
                s.close()
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Direct: Backend/Resource error", str(e))
            self.dc_append(f"Backend/Resource error: {e}")

    def dc_apply_settings(self):
        try:
            target_v = clamp(self.dc_voltage.value(), 0.0, MAX_VOLT)
            target_i = clamp(self.dc_current.value(), 0.0, MAX_CURR)
            s = self.dc_session(); h = s.open()
            h.write(f"CURR {target_i}")
            if self.dc_ramp.isChecked():
                try:
                    v_now = float(h.query("VOLT?"))
                except Exception:
                    v_now = None
                v_target = target_v
                step = max(0.01, self.dc_step.value())
                delay = max(0.0, self.dc_delay.value())
                if v_now is None or not np.isfinite(v_now):
                    h.write(f"VOLT {v_target}")
                else:
                    if v_now < v_target:
                        vv = v_now
                        while vv < v_target:
                            vv = min(v_target, vv + step); h.write(f"VOLT {vv}"); time.sleep(delay)
                    else:
                        vv = v_now
                        while vv > v_target:
                            vv = max(v_target, vv - step); h.write(f"VOLT {vv}"); time.sleep(delay)
            else:
                h.write(f"VOLT {target_v}")
            self.dc_append(f"Applied: VOLT={target_v} V, CURR={target_i} A")
            s.close()
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Direct: Apply failed", str(e))
            self.dc_append(f"Apply failed: {e}")

    def dc_output(self, on: bool):
        try:
            s = self.dc_session(); h = s.open()
            h.write("OUTP ON" if on else "OUTP OFF")
            self.dc_append("Output ON" if on else "Output OFF")
            s.close()
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Direct: Output failed", str(e))
            self.dc_append(f"Output failed: {e}")

    def dc_readback(self):
        try:
            s = self.dc_session(); h = s.open()
            try:
                v = float(h.query("MEAS:VOLT?"))
            except Exception:
                v = float(h.query("VOLT?"))
            try:
                i = float(h.query("MEAS:CURR?"))
            except Exception:
                i = float(h.query("CURR?"))
            self.dc_append(f"Readback: V={v:.6g} V, I={i:.6g} A")
            s.close()
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Direct: Readback failed", str(e))
            self.dc_append(f"Readback failed: {e}")

    # ===== Profile tab actions =====
    def p_add_row(self):
        r = self.p_table.rowCount()
        self.p_table.insertRow(r)
        defaults = [0.0, 0.0, 1.0, 0.2, 0.05]
        for c, val in enumerate(defaults):
            item = QtWidgets.QTableWidgetItem(str(val))
            self.p_table.setItem(r, c, item)

    def p_del_row(self):
        r = self.p_table.currentRow()
        if r >= 0:
            self.p_table.removeRow(r)

    def p_clear_all(self):
        self.p_table.setRowCount(0)

    def _collect_steps(self):
        steps = []
        for r in range(self.p_table.rowCount()):
            def _get(c, fallback):
                it = self.p_table.item(r, c)
                try: return float(it.text()) if it else fallback
                except Exception: return fallback
            v = clamp(_get(0, 0.0), 0.0, MAX_VOLT)
            i = clamp(_get(1, 0.0), 0.0, MAX_CURR)
            dt = max(0.0, _get(2, 0.0))
            step = max(0.0, _get(3, 0.0))
            dly = max(0.0, _get(4, 0.0))
            steps.append({"v": v, "i": i, "dt": dt, "step": step, "delay": dly})
        return steps

    def p_run_profile(self):
        steps = self._collect_steps()
        if not steps:
            QtWidgets.QMessageBox.warning(self, "Profile", "Add at least one step.")
            return

        # reset plot/stats/csv
        self.t_data.clear(); self.v_data.clear(); self.i_data.clear(); self.p_data.clear()
        self.curve_v.setData([], []); self.curve_i.setData([], []); self.curve_p.setData([], [])
        self._reset_stats()
        self.curve_v.setVisible(self.voltage_check.isChecked())
        self.curve_i.setVisible(self.current_check.isChecked())
        self.curve_v.setVisible(self.voltage_check.isChecked())
        self.curve_i.setVisible(self.current_check.isChecked())
        self.curve_p.setVisible(self.power_check.isChecked())
        try:
            self._csv_open("HP6655A_profile")
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "CSV error", f"Cannot open CSV:\n{e}")
            return

        resource = self.p_resource.text().strip()
        backend = "" if self.p_backend.currentIndex() == 0 else "@py"
        sr = self.p_samplerate.value()
        self.profile_worker = ProfileThread(resource, backend, steps, sr, self.p_off_after.isChecked(), self.p_rampdown.isChecked())
        self.profile_worker.data.connect(self.on_data)
        self.profile_worker.log.connect(self.append_log)
        self.profile_worker.finished_clean.connect(self.on_profile_finished)
        self.profile_worker.stat_bits.connect(self.on_stat_bits)
        self.profile_worker.outp_state.connect(self.on_outp_state)
        self.profile_worker.start()
        self.p_run.setEnabled(False); self.p_stop.setEnabled(True)
        self.status_bar.showMessage("Profile running...")

    def p_stop_profile(self):
        if self.profile_worker:
            self.profile_worker.stop()
            self.append_log("Profile stop requested.")

    def on_profile_finished(self):
        self.p_run.setEnabled(True); self.p_stop.setEnabled(False)
        self.status_bar.showMessage("Profile finished.", 3000)
        self._csv_close()
        self._save_last_settings()

    # ===== Load tab actions =====
    def discharge_now(self):
        try:
            session = VisaSession(self.resource_edit.text().strip(), "" if self.backend_combo.currentIndex()==0 else "@py")
            h = session.open()
            # conservative ramp-down
            try:
                v_now = float(h.query("VOLT?"))
            except Exception:
                v_now = None
            target = 0.0; step = 0.1; delay = 0.02
            if v_now is None or not np.isfinite(v_now):
                h.write("VOLT 0")
            else:
                if v_now > target:
                    vv = v_now
                    while vv > target:
                        vv = max(target, vv - step); h.write(f"VOLT {vv}"); time.sleep(delay)
            h.write("OUTP OFF")
            session.close()
            self.load_append("Discharge complete: VOLT->0 V, OUTP OFF.")
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Discharge failed", str(e))

    # ===== Events =====
    def closeEvent(self, event):
        try:
            if hasattr(self, "worker") and self.worker and self.worker.isRunning():
                self.worker.stop(); self.worker.wait(3000)
            if hasattr(self, "profile_worker") and self.profile_worker and self.profile_worker.isRunning():
                self.profile_worker.stop(); self.profile_worker.wait(3000)
        except Exception:
            pass
        self._csv_close()
        self._save_last_settings()
        super().closeEvent(event)


def main():
    app = QtWidgets.QApplication(sys.argv)
    pg.setConfigOptions(antialias=True)
    w = MainWindow()
    w.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
