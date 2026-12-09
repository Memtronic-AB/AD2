"""
   TSIL Board (KA-31080, DOC-MEG-0013752 Rev 14 / R08C) - test GUI for Analog Discovery 2

   Control over I2C (PCA9554 / PCA9540B / PCA9555), reading of the ADS8326 ADC over SPI.

   Usage:
       python TSIL_GUI.py          real hardware (Analog Discovery 2 + WaveForms runtime, dwf.dll)
       python TSIL_GUI.py --sim    simulated hardware, for trying out the GUI

   AD2 wiring (change the constants below if needed). The board has its own supply;
   do NOT connect AD2 V+/V-. Connect GND only.

       AD2 DIO   Signal        TSIL J9 pin
       DIO 8     SCL           2
       DIO 9     SDA           1
       DIO 0     CS            3
       DIO 1     SCLK          4
       DIO 3     ANA1_DATA     8
       DIO 4     ANA2_DATA     7
       DIO 5     ANA3_DATA     10
       DIO 6     ANA4_DATA     9
       DIO 2     (MOSI, not connected to the board - the DWF SPI engine needs a pin)
       GND       GND           5, 6, 15-18

   Facts read from the schematic (sheets 2, 9-12, 17):
       U1  PCA9554 @0x20 (main bus): IO0=DCDC1_SHDN IO1=DCDC2_SHDN IO2=DCDC3_SHDN IO7=I_DATA_SEL
           SHDN is active HIGH (pull-up + 2N7002 pulls the LT3439 SHDN low) => drive LOW to enable.
       IC1 PCA9540B @0x70: control 0x04 = channel 0 (R1,R2,U,I), 0x05 = channel 1 (ANA1..4)
       ANA1..4 PCA9555 @0x21..0x24 (A0..A2 strapped on the main board)
           P00-P02 A_MUX_A0-2 (ADG1407), P03-P04 A_GAIN_A0-1 (AD8253: 1/10/100/1000),
           P05 A_RANGE_2V5_REL, P06 A_RANGE_12V5_REL, P07 A_RANGE_400V_REL,
           P10 I_RANGE_REL_A, P11 I_OFFS_REL_A
       ADC ADS8326 (16 bit, unipolar 0..Vref, Vref=5 V), CS/SCLK shared, one DATA line per board.

   ASSUMPTIONS TO VERIFY ON THE BENCH (marked with ASSUMPTION below):
       - ADC frame: 24 SCLK, 1 null bit, 16 data bits => code = (raw24 >> 5) & 0xFFFF
       - Signal path maps -2.5..+2.5 V (amplifier output) to 0..5 V at the ADC, non inverting
       - Names of the 8 mux inputs (MUX_NAMES) - check against sheet 9, U18 ADG1407

   Requires: Python 3, tkinter, matplotlib, Digilent WaveForms runtime (dwf.dll)
"""

import sys
import time
import math
import random
import queue
import threading
import csv
import datetime
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

import matplotlib
matplotlib.use("TkAgg")
from matplotlib.figure import Figure
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg

# ----------------------------------------------------------------------------------------------
#  Configuration
# ----------------------------------------------------------------------------------------------
PIN_SCL = 8
PIN_SDA = 9
PIN_CS = 0
PIN_SCLK = 1
PIN_MOSI = 2
PIN_DATA = {0: 3, 1: 4, 2: 5, 3: 6}       # ANA1..ANA4 -> AD2 DIO number

I2C_RATE_HZ = 100e3
SPI_RATE_HZ = 1e6

ADDR_IO_MAIN = 0x20     # U1 PCA9554 on the main board
ADDR_MUX_I2C = 0x70     # IC1 PCA9540B
ADDR_ANA = [0x21, 0x22, 0x23, 0x24]       # ANA1..4 PCA9555
MUX_CTRL_CH1 = 0x05     # PCA9540B: enable (bit2) + channel 1

DCDC_BITS = [0, 1, 2]   # IO0..IO2 on U1, active LOW = converter on
DCDC_DELAY_S = 1.0      # delay between each DCDC being enabled / settle time after

VREF = 5.0                              # ADS8326 reference (ADR425)
ADC_SHIFT = 5                           # ASSUMPTION: 3 leading bits (2 hi-Z + 1 null) in a 24 bit frame
ADC_MIDSCALE_V = 2.5                    # ASSUMPTION: 0 V at amplifier output = 2.5 V at ADC

GAINS = [1, 10, 100, 1000]              # AD8253 A1A0 = 00, 01, 10, 11
RANGES = ["None", "2V5", "12V5", "400V"]  # P05, P06, P07 (exclusive in this GUI)
# ASSUMPTION: mux input names. S1..S8 -> A2A1A0 = 000..111. Check against sheet 9 / ADG1407 and edit.
MUX_NAMES = ["S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8"]
CHANNELS = ["Analog1", "Analog2", "Analog3", "Analog4"]

# PCA9555 registers
REG_OUT0, REG_OUT1, REG_CFG0, REG_CFG1 = 0x02, 0x03, 0x06, 0x07
# PCA9554 registers
REG9554_OUT, REG9554_CFG = 0x01, 0x03


# ----------------------------------------------------------------------------------------------
#  Hardware back ends
# ----------------------------------------------------------------------------------------------
class AD2Hardware:
    """Analog Discovery 2 through the WaveForms SDK (dwf.dll)."""

    def __init__(self, adc_shift=ADC_SHIFT):
        from ctypes import cdll, c_int, c_double, byref, create_string_buffer
        self.c = __import__("ctypes")
        self.lock = threading.RLock()
        self.adc_shift = adc_shift
        self.hdwf = self.c.c_int(0)
        if sys.platform.startswith("win"):
            self.dwf = cdll.LoadLibrary("dwf.dll")
        elif sys.platform.startswith("darwin"):
            self.dwf = cdll.LoadLibrary("/Library/Frameworks/dwf.framework/dwf")
        else:
            self.dwf = cdll.LoadLibrary("libdwf.so")
        self.ana_init = set()
        self.u1_out = 0xFF
        self.i2c_channel = None

    # -- helpers --
    def _err(self):
        buf = self.c.create_string_buffer(512)
        self.dwf.FDwfGetLastErrorMsg(buf)
        return buf.value.decode(errors="replace")

    def open(self):
        c = self.c
        with self.lock:
            # Same device configuration (3 = 16 kS digital buffers) as the working scripts (AD2.OpenAD2(3))
            self.dwf.FDwfDeviceConfigOpen(c.c_int(-1), c.c_int(3), c.byref(self.hdwf))
            if self.hdwf.value == 0:
                raise IOError("Could not open Analog Discovery: " + self._err())
            # Digital I/O only changes when FDwfDigitalIOConfigure is called (as in the SDK sample Digital_Spi_I2C.py)
            self.dwf.FDwfDeviceAutoConfigureSet(self.hdwf, c.c_int(0))
            self.mode = None
            # I2C settings
            nak = c.c_int()
            self.dwf.FDwfDigitalI2cRateSet(self.hdwf, c.c_double(I2C_RATE_HZ))
            self.dwf.FDwfDigitalI2cSclSet(self.hdwf, c.c_int(PIN_SCL))
            self.dwf.FDwfDigitalI2cSdaSet(self.hdwf, c.c_int(PIN_SDA))
            # SPI settings
            d = self.dwf
            d.FDwfDigitalSpiClockSet(self.hdwf, c.c_int(PIN_SCLK))
            d.FDwfDigitalSpiFrequencySet(self.hdwf, c.c_double(SPI_RATE_HZ))
            d.FDwfDigitalSpiDataSet(self.hdwf, c.c_int(0), c.c_int(PIN_MOSI))
            d.FDwfDigitalSpiDataSet(self.hdwf, c.c_int(1), c.c_int(PIN_DATA[0]))
            d.FDwfDigitalSpiIdleSet(self.hdwf, c.c_int(0), c.c_int(3))   # 3 = high impedance
            d.FDwfDigitalSpiIdleSet(self.hdwf, c.c_int(1), c.c_int(3))
            d.FDwfDigitalSpiModeSet(self.hdwf, c.c_int(0))               # CPOL=0, CPHA=0
            d.FDwfDigitalSpiOrderSet(self.hdwf, c.c_int(1))              # MSB first
            d.FDwfDigitalSpiSelect(self.hdwf, c.c_int(PIN_CS), c.c_int(1))
            self._spi_pin = PIN_DATA[0]
            # I2C and SPI share the digital-out engine: switch mode on demand (see _mode_i2c/_mode_spi)
            self._mode_i2c()
            self.dwf.FDwfDigitalI2cClear(self.hdwf, c.byref(nak))
            if nak.value == 0:
                raise IOError("I2C bus error - SCL/SDA not high. Check wiring, board supply and pull-ups")

    def _mode_i2c(self):
        """Hold CS high and SCLK low with plain IO, reset the digital-out engine, hand it to I2C."""
        if self.mode == "i2c":
            return
        c, d = self.c, self.dwf
        d.FDwfDigitalIOOutputEnableSet(self.hdwf, c.c_uint((1 << PIN_CS) | (1 << PIN_SCLK)))
        d.FDwfDigitalIOOutputSet(self.hdwf, c.c_uint(1 << PIN_CS))
        d.FDwfDigitalIOConfigure(self.hdwf)
        d.FDwfDigitalOutReset(self.hdwf)
        self.mode = "i2c"

    def _mode_spi(self):
        """Reset the digital-out engine, hand it to SPI and release CS/SCLK from plain IO."""
        if self.mode == "spi":
            return
        c, d = self.c, self.dwf
        d.FDwfDigitalOutReset(self.hdwf)
        d.FDwfDigitalSpiWriteOne(self.hdwf, c.c_int(1), c.c_int(0), c.c_int(0))   # start driving clock and data
        d.FDwfDigitalIOReset(self.hdwf)
        d.FDwfDigitalIOConfigure(self.hdwf)
        self.mode = "spi"

    def close(self):
        with self.lock:
            if self.hdwf.value:
                self.dwf.FDwfDeviceCloseAll()
                self.hdwf = self.c.c_int(0)

    def _i2c_write(self, addr, data):
        c = self.c
        self._mode_i2c()
        buf = (c.c_ubyte * len(data))(*data)
        nak = c.c_int()
        self.dwf.FDwfDigitalI2cWrite(self.hdwf, c.c_int(addr << 1), buf, c.c_int(len(data)), c.byref(nak))
        if nak.value != 0:
            raise IOError("I2C NAK at address 0x%02X (NAK at byte %d)" % (addr, nak.value))

    def _scan_once(self):
        """Return the 7-bit addresses that ACK a one byte write of 0x00 (register pointer / harmless)."""
        c = self.c
        self._mode_i2c()
        found = []
        buf = (c.c_ubyte * 1)(0)
        for addr in range(0x08, 0x78):
            nak = c.c_int()
            self.dwf.FDwfDigitalI2cWrite(self.hdwf, c.c_int(addr << 1), buf, c.c_int(1), c.byref(nak))
            if nak.value == 0:
                found.append(addr)
        return found

    def diagnose(self):
        """Scan the bus; if nothing answers, try again with SCL and SDA swapped. Returns a text."""
        c = self.c
        with self.lock:
            nak = c.c_int()
            found = self._scan_once()
            txt = "I2C scan (SCL=DIO%d, SDA=DIO%d): %s" % (
                PIN_SCL, PIN_SDA, ", ".join("0x%02X" % a for a in found) or "no device answered")
            if not found:
                self.dwf.FDwfDigitalI2cSclSet(self.hdwf, c.c_int(PIN_SDA))
                self.dwf.FDwfDigitalI2cSdaSet(self.hdwf, c.c_int(PIN_SCL))
                self.dwf.FDwfDigitalI2cClear(self.hdwf, c.byref(nak))
                swapped = self._scan_once()
                self.dwf.FDwfDigitalI2cSclSet(self.hdwf, c.c_int(PIN_SCL))      # restore
                self.dwf.FDwfDigitalI2cSdaSet(self.hdwf, c.c_int(PIN_SDA))
                self.dwf.FDwfDigitalI2cClear(self.hdwf, c.byref(nak))
                if swapped:
                    txt += ("\nWith SCL/SDA SWAPPED these answered: %s -> swap the wires "
                            "(J9: SDA = pin 1, SCL = pin 2)" % ", ".join("0x%02X" % a for a in swapped))
                else:
                    txt += "\nNothing answered with SCL/SDA swapped either: check board supply, GND and wiring."
            else:
                txt += "\nExpected on a working board: 0x20 (U1), 0x50 (EEPROM), 0x70 (PCA9540B)."
            return txt

    # -- board control --
    def set_dcdc(self, dcdc_index, on):
        """dcdc_index 0..2 -> DCDC1..3. Active low."""
        with self.lock:
            bit = 1 << DCDC_BITS[dcdc_index]
            if on:
                self.u1_out &= ~bit
            else:
                self.u1_out |= bit
            self._i2c_write(ADDR_IO_MAIN, [REG9554_OUT, self.u1_out])
            cfg = 0xFF
            for b in DCDC_BITS:
                cfg &= ~(1 << b)           # outputs
            self._i2c_write(ADDR_IO_MAIN, [REG9554_CFG, cfg])

    def init_dcdc_off(self):
        with self.lock:
            self.u1_out = 0xFF
            self.ana_init.clear()
            self.i2c_channel = None
            self._i2c_write(ADDR_IO_MAIN, [REG9554_OUT, self.u1_out])
            cfg = 0xFF
            for b in DCDC_BITS:
                cfg &= ~(1 << b)
            self._i2c_write(ADDR_IO_MAIN, [REG9554_CFG, cfg])

    def _select_i2c_branch(self):
        if self.i2c_channel != 1:
            self._i2c_write(ADDR_MUX_I2C, [MUX_CTRL_CH1])
            self.i2c_channel = 1

    def write_ana(self, ch, port0, port1):
        """Write both output ports of the PCA9555 on board ANA(ch+1)."""
        with self.lock:
            self._select_i2c_branch()
            addr = ADDR_ANA[ch]
            self._i2c_write(addr, [REG_OUT0, port0, port1])          # auto-increments to OUT1
            if ch not in self.ana_init:
                self._i2c_write(addr, [REG_CFG0, 0x00, 0x00])        # all outputs
                self.ana_init.add(ch)

    # -- ADC --
    def read_adc(self, ch):
        c = self.c
        with self.lock:
            self._mode_spi()
            pin = PIN_DATA[ch]
            if pin != self._spi_pin:
                self.dwf.FDwfDigitalSpiDataSet(self.hdwf, c.c_int(1), c.c_int(pin))
                self.dwf.FDwfDigitalSpiIdleSet(self.hdwf, c.c_int(1), c.c_int(3))
                self._spi_pin = pin
            buf = (c.c_ubyte * 3)()
            self.dwf.FDwfDigitalSpiSelect(self.hdwf, c.c_int(PIN_CS), c.c_int(0))
            self.dwf.FDwfDigitalSpiRead(self.hdwf, c.c_int(1), c.c_int(8), buf, c.c_int(3))
            self.dwf.FDwfDigitalSpiSelect(self.hdwf, c.c_int(PIN_CS), c.c_int(1))
            raw = (buf[0] << 16) | (buf[1] << 8) | buf[2]
            return (raw >> self.adc_shift) & 0xFFFF


class SimHardware:
    """Stand-in without hardware, for trying out the GUI."""

    def __init__(self, adc_shift=ADC_SHIFT):
        self.lock = threading.RLock()
        self.adc_shift = adc_shift
        self.t0 = time.time()
        self.state = {}
        self.log = []

    def open(self):
        self.log.append("open")

    def close(self):
        self.log.append("close")

    def set_dcdc(self, i, on):
        self.log.append("dcdc%d=%d" % (i + 1, on))

    def init_dcdc_off(self):
        self.log.append("init")

    def write_ana(self, ch, p0, p1):
        self.state[ch] = (p0, p1)
        self.log.append("ana%d p0=%02X p1=%02X" % (ch + 1, p0, p1))

    def read_adc(self, ch):
        p0, _ = self.state.get(ch, (0, 0))
        gain = GAINS[(p0 >> 3) & 3]
        t = time.time() - self.t0
        v_amp = min(2.5, max(-2.5, 0.001 * gain * math.sin(2 * math.pi * 0.2 * t) + random.gauss(0, 0.0005 * gain)))
        code = int((v_amp + ADC_MIDSCALE_V) / VREF * 65536)
        return max(0, min(65535, code))


# ----------------------------------------------------------------------------------------------
#  GUI
# ----------------------------------------------------------------------------------------------
class App:
    Y_MODES = ["ADC code", "ADC voltage [V]", "Input (Vadc-2.5)/gain [V]"]

    def __init__(self, root, hw):
        self.root = root
        self.hw = hw
        self.powered = False
        self.connected = False
        self.sampling = False
        self.samples = []                  # (t, wall, ch, mux, gain, range, irange, ioffs, code)
        self.q = queue.Queue()
        self.stop_evt = threading.Event()
        self.thread = None
        self.cur_meta = (0, 0, 1, "None", 0, 0)
        self.t_start = None

        root.title("TSIL Board - AD2 control")
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._build()
        self._set_enabled()
        self.root.after(100, self._poll)

    # -- GUI construction --
    def _build(self):
        r = self.root
        top = ttk.Frame(r, padding=6)
        top.pack(side="left", fill="y")

        f = ttk.LabelFrame(top, text="1. Board power (DCDC1-3)", padding=6)
        f.pack(fill="x")
        self.btn_power = ttk.Button(f, text="Connect + power on DCDC", command=self.power_on)
        self.btn_power.pack(fill="x")
        self.btn_off = ttk.Button(f, text="Power off DCDC + disconnect", command=self.power_off)
        self.btn_off.pack(fill="x", pady=(4, 0))
        self.lbl_status = ttk.Label(f, text="Not connected", wraplength=230, foreground="gray30")
        self.lbl_status.pack(fill="x", pady=(4, 0))

        f = ttk.LabelFrame(top, text="2. Channel", padding=6)
        f.pack(fill="x", pady=(8, 0))
        self.ch_var = tk.IntVar(value=0)
        for i, name in enumerate(CHANNELS):
            ttk.Radiobutton(f, text=name, value=i, variable=self.ch_var,
                            command=self.on_channel).pack(anchor="w")
        self.channel_widgets = []

        f = ttk.LabelFrame(top, text="3. Mux / gain / relays", padding=6)
        f.pack(fill="x", pady=(8, 0))
        self.mux_var = tk.IntVar(value=0)
        self.gain_var = tk.IntVar(value=0)
        self.range_var = tk.StringVar(value="None")
        self.irange_var = tk.IntVar(value=0)
        self.ioffs_var = tk.IntVar(value=0)

        ttk.Label(f, text="Mux input (ADG1407):").grid(row=0, column=0, sticky="w")
        self.cb_mux = ttk.Combobox(f, state="readonly", width=12,
                                   values=["%d: %s" % (i, n) for i, n in enumerate(MUX_NAMES)])
        self.cb_mux.current(0)
        self.cb_mux.grid(row=0, column=1, sticky="w")
        self.cb_mux.bind("<<ComboboxSelected>>", lambda e: self.on_controls())

        ttk.Label(f, text="Gain (AD8253):").grid(row=1, column=0, sticky="w", pady=(4, 0))
        gf = ttk.Frame(f)
        gf.grid(row=1, column=1, sticky="w", pady=(4, 0))
        for i, g in enumerate(GAINS):
            ttk.Radiobutton(gf, text="x%d" % g, value=i, variable=self.gain_var,
                            command=self.on_controls).pack(side="left")

        ttk.Label(f, text="Voltage range relay:").grid(row=2, column=0, sticky="w", pady=(4, 0))
        rf = ttk.Frame(f)
        rf.grid(row=2, column=1, sticky="w", pady=(4, 0))
        for name in RANGES:
            ttk.Radiobutton(rf, text=name, value=name, variable=self.range_var,
                            command=self.on_controls).pack(side="left")

        ttk.Checkbutton(f, text="I_RANGE_REL (current range relay)", variable=self.irange_var,
                        command=self.on_controls).grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Checkbutton(f, text="I_OFFS_REL (offset relay)", variable=self.ioffs_var,
                        command=self.on_controls).grid(row=4, column=0, columnspan=2, sticky="w")
        self.lbl_regs = ttk.Label(f, text="PCA9555 out: --", foreground="gray30")
        self.lbl_regs.grid(row=5, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.channel_widgets += [self.cb_mux]

        f = ttk.LabelFrame(top, text="4. ADC sampling (SPI)", padding=6)
        f.pack(fill="x", pady=(8, 0))
        self.rate_var = tk.DoubleVar(value=10.0)
        self.win_var = tk.IntVar(value=60)
        self.shift_var = tk.IntVar(value=ADC_SHIFT)
        ttk.Label(f, text="Sample rate [Hz]").grid(row=0, column=0, sticky="w")
        ttk.Spinbox(f, from_=0.1, to=100, increment=1, textvariable=self.rate_var, width=7).grid(row=0, column=1)
        ttk.Label(f, text="Plot window [s, 0=all]").grid(row=1, column=0, sticky="w")
        ttk.Spinbox(f, from_=0, to=36000, increment=10, textvariable=self.win_var, width=7).grid(row=1, column=1)
        ttk.Label(f, text="ADC bit shift").grid(row=2, column=0, sticky="w")
        ttk.Spinbox(f, from_=0, to=8, textvariable=self.shift_var, width=7,
                    command=self.on_shift).grid(row=2, column=1)
        self.btn_start = ttk.Button(f, text="Start", command=self.start)
        self.btn_start.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        self.btn_stop = ttk.Button(f, text="Stop", command=self.stop)
        self.btn_stop.grid(row=3, column=1, sticky="ew", pady=(6, 0))
        self.btn_clear = ttk.Button(f, text="Clear data", command=self.clear)
        self.btn_clear.grid(row=4, column=0, sticky="ew", pady=(4, 0))
        self.btn_save = ttk.Button(f, text="Save CSV...", command=self.save)
        self.btn_save.grid(row=4, column=1, sticky="ew", pady=(4, 0))
        ttk.Label(f, text="Y axis").grid(row=5, column=0, sticky="w", pady=(6, 0))
        self.cb_y = ttk.Combobox(f, state="readonly", values=self.Y_MODES, width=24)
        self.cb_y.current(2)
        self.cb_y.grid(row=5, column=1, pady=(6, 0))
        self.lbl_val = ttk.Label(f, text="-", font=("Segoe UI", 11, "bold"))
        self.lbl_val.grid(row=6, column=0, columnspan=2, sticky="w", pady=(6, 0))

        right = ttk.Frame(r, padding=6)
        right.pack(side="left", fill="both", expand=True)
        self.fig = Figure(figsize=(7, 4.5), dpi=100)
        self.ax = self.fig.add_subplot(111)
        self.ax.set_xlabel("Time [s]")
        self.ax.grid(True)
        (self.line,) = self.ax.plot([], [], "-", lw=1)
        self.canvas = FigureCanvasTkAgg(self.fig, master=right)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.lbl_info = ttk.Label(right, text="0 samples")
        self.lbl_info.pack(anchor="w")

    def _set_enabled(self):
        def st(widget, on):
            try:
                widget.configure(state="normal" if on else "disabled")
            except tk.TclError:
                pass

        def rec(w, on):
            for ch in w.winfo_children():
                if isinstance(ch, (ttk.Radiobutton, ttk.Checkbutton, ttk.Button, ttk.Spinbox)):
                    if ch in (self.btn_power, self.btn_off):
                        continue
                    st(ch, on)
                elif isinstance(ch, ttk.Combobox):
                    ch.configure(state="readonly" if on else "disabled")
                rec(ch, on)

        rec(self.root, self.powered)
        self.btn_power.configure(state="disabled" if self.connected else "normal")
        self.btn_off.configure(state="normal" if self.connected else "disabled")
        if self.powered:
            self.btn_start.configure(state="disabled" if self.sampling else "normal")
            self.btn_stop.configure(state="normal" if self.sampling else "disabled")

    # -- status helper --
    def status(self, text, err=False):
        self.lbl_status.configure(text=text, foreground="red" if err else "gray30")

    # -- power --
    def power_on(self):
        self.btn_power.configure(state="disabled")
        self.status("Connecting...")
        threading.Thread(target=self._power_on_worker, daemon=True).start()

    def _power_on_worker(self):
        try:
            self.hw.open()
            self.connected = True
            try:
                self.hw.init_dcdc_off()
            except IOError as e:
                diag = getattr(self.hw, "diagnose", None)
                raise IOError("%s\n\n%s" % (e, diag() if diag else ""))
            for i in range(3):
                self.q.put(("status", "Enabling DCDC%d..." % (i + 1)))
                self.hw.set_dcdc(i, True)
                time.sleep(DCDC_DELAY_S)
            self.q.put(("powered", None))
        except Exception as e:
            self.q.put(("error", str(e)))

    def power_off(self):
        self.stop()
        try:
            if self.connected:
                self._all_relays_off()
                for i in range(3):
                    self.hw.set_dcdc(i, False)
        except Exception as e:
            self.status("Power-off error: %s" % e, True)
        try:
            self.hw.close()
        except Exception:
            pass
        self.connected = False
        self.powered = False
        self.status("Not connected")
        self._set_enabled()

    def _all_relays_off(self):
        for ch in range(4):
            try:
                self.hw.write_ana(ch, 0, 0)
            except Exception:
                pass

    # -- channel / controls --
    def on_channel(self):
        self.on_controls()

    def _collect(self):
        ch = self.ch_var.get()
        mux = self.cb_mux.current()
        gain = self.gain_var.get()
        rng = self.range_var.get()
        irange = self.irange_var.get()
        ioffs = self.ioffs_var.get()
        p0 = mux | (gain << 3)
        if rng == "2V5":
            p0 |= 1 << 5
        elif rng == "12V5":
            p0 |= 1 << 6
        elif rng == "400V":
            p0 |= 1 << 7
        p1 = (1 if irange else 0) | (2 if ioffs else 0)
        return ch, mux, gain, rng, irange, ioffs, p0, p1

    def on_controls(self):
        if not self.powered:
            return
        ch, mux, gain, rng, irange, ioffs, p0, p1 = self._collect()
        try:
            self.hw.write_ana(ch, p0, p1)
        except Exception as e:
            self.status("I2C error: %s" % e, True)
            messagebox.showerror("I2C error", str(e))
            return
        self.cur_meta = (ch, mux, gain, rng, irange, ioffs)
        self.lbl_regs.configure(text="PCA9555 @0x%02X  P0=0x%02X  P1=0x%02X" % (ADDR_ANA[ch], p0, p1))

    def on_shift(self):
        try:
            self.hw.adc_shift = int(self.shift_var.get())
        except Exception:
            pass

    # -- sampling --
    def start(self):
        if self.sampling or not self.powered:
            return
        self.on_controls()
        try:
            self.period = 1.0 / max(0.1, float(self.rate_var.get()))   # Tk variables must be read in the GUI thread
        except (tk.TclError, ValueError):
            self.period = 0.1
        self.stop_evt.clear()
        self.sampling = True
        if self.t_start is None or not self.samples:
            self.t_start = time.perf_counter()
        self.thread = threading.Thread(target=self._sample_loop, daemon=True)
        self.thread.start()
        self._set_enabled()

    def stop(self):
        if self.sampling:
            self.stop_evt.set()
            if self.thread:
                self.thread.join(timeout=2)
        self.sampling = False
        if self.powered:
            self._set_enabled()

    def _sample_loop(self):
        period = self.period
        nxt = time.perf_counter()
        while not self.stop_evt.is_set():
            ch, mux, gain, rng, irange, ioffs = self.cur_meta
            try:
                code = self.hw.read_adc(ch)
            except Exception as e:
                self.q.put(("error", "ADC read failed: %s" % e))
                self.q.put(("stopped", None))
                return
            t = time.perf_counter() - self.t_start
            self.samples.append((t, datetime.datetime.now().isoformat(timespec="milliseconds"),
                                 ch, mux, gain, rng, irange, ioffs, code))
            nxt += period
            delay = nxt - time.perf_counter()
            if delay > 0:
                self.stop_evt.wait(delay)
            else:
                nxt = time.perf_counter()

    def clear(self):
        self.samples.clear()
        self.t_start = time.perf_counter()
        self._redraw()

    # -- conversion --
    @staticmethod
    def convert(code, gain_idx):
        v_adc = VREF * code / 65536.0
        v_in = (v_adc - ADC_MIDSCALE_V) / GAINS[gain_idx]
        return v_adc, v_in

    def _yvalue(self, s, mode):
        code, gi = s[8], s[4]
        if mode == 0:
            return code
        v_adc, v_in = self.convert(code, gi)
        return v_adc if mode == 1 else v_in

    # -- plotting --
    def _poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "status":
                    self.status(payload)
                elif kind == "powered":
                    self.powered = True
                    self.status("DCDC1-3 on. Board ready.")
                    self._set_enabled()
                    self.on_controls()
                elif kind == "error":
                    self.status(payload, True)
                    messagebox.showerror("Error", payload)
                    if not self.powered:
                        try:
                            self.hw.close()
                        except Exception:
                            pass
                        self.connected = False
                        self._set_enabled()
                elif kind == "stopped":
                    self.sampling = False
                    self._set_enabled()
        except queue.Empty:
            pass
        if self.samples:
            self._redraw()
        self.root.after(200, self._poll)

    def _redraw(self):
        mode = self.cb_y.current()
        data = self.samples[:]
        if data:
            win = self.win_var.get() if isinstance(self.win_var.get(), int) else 0
            if win and win > 0:
                tmax = data[-1][0]
                data = [s for s in data if s[0] >= tmax - win]
            xs = [s[0] for s in data]
            ys = [self._yvalue(s, mode) for s in data]
            self.line.set_data(xs, ys)
            self.ax.relim()
            self.ax.autoscale_view()
            last = data[-1]
            v_adc, v_in = self.convert(last[8], last[4])
            self.lbl_val.configure(text="code %5d   Vadc %.4f V   Vin %.5f V" % (last[8], v_adc, v_in))
            self.lbl_info.configure(text="%d samples, %s, last t = %.1f s" % (
                len(self.samples), CHANNELS[last[2]], last[0]))
        else:
            self.line.set_data([], [])
            self.lbl_info.configure(text="0 samples")
        self.ax.set_ylabel(self.Y_MODES[mode])
        self.canvas.draw_idle()

    # -- file --
    def save(self):
        if not self.samples:
            messagebox.showinfo("Save", "No data to save.")
            return
        fn = filedialog.asksaveasfilename(
            defaultextension=".csv", filetypes=[("CSV", "*.csv")],
            initialfile="TSIL_%s.csv" % datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
        if not fn:
            return
        with open(fn, "w", newline="") as fh:
            fh.write("# TSIL Board ADC log, ADS8326 Vref=%.3f V, midscale=%.3f V, bit shift=%d\n" % (
                VREF, ADC_MIDSCALE_V, self.hw.adc_shift))
            w = csv.writer(fh)
            w.writerow(["time_s", "timestamp", "channel", "mux", "mux_name", "gain", "range", "i_range_rel",
                        "i_offs_rel", "adc_code", "v_adc", "v_in_(vadc-2.5)/gain"])
            for (t, wall, ch, mux, gi, rng, ir, io, code) in self.samples:
                v_adc, v_in = self.convert(code, gi)
                w.writerow(["%.3f" % t, wall, CHANNELS[ch], mux, MUX_NAMES[mux], GAINS[gi], rng, ir, io,
                            code, "%.6f" % v_adc, "%.7f" % v_in])
        self.status("Saved %d samples to %s" % (len(self.samples), fn))

    def on_close(self):
        try:
            self.power_off()
        finally:
            self.root.destroy()


def main():
    sim = "--sim" in sys.argv
    hw = SimHardware() if sim else AD2Hardware()
    root = tk.Tk()
    App(root, hw)
    root.mainloop()


if __name__ == "__main__":
    main()
