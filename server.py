#!/usr/bin/env python3
"""
Siglent SDM3055X-E Digital Multimeter MCP Server
==================================================
Model Context Protocol server for remote control of Siglent SDM3000
series digital multimeters via TCP/IP (SCPI over socket on port 5024).

Based on: SDM Programming Manual CN03-2
Protocol: IEEE 488.2 + SCPI over raw TCP socket (port 5024)

Compatible with: SDM3045X, SDM3055X, SDM3055X-E, SDM3065X

Usage:
    pip install mcp
    python server.py
"""

from __future__ import annotations

import socket
import time
import logging
import os
from typing import Any, Callable, Optional

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

# ── Logging ──────────────────────────────────────────────────────────────────
LOG_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(LOG_DIR, "sdm_mcp.log")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("sdm_mcp")

# ── Constants ────────────────────────────────────────────────────────────────
SCPI_PORT = 5024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
READ_CHUNK = 4096

# Measurement functions specific to SDM3055X-E
MEASURE_FUNCTIONS = [
    "VOLTage:DC", "VOLTage:AC",           # DC/AC Voltage
    "CURRent:DC", "CURRent:AC",           # DC/AC Current
    "RESistance", "FRESistance",           # 2-wire / 4-wire resistance
    "FREQuency", "PERiod",                 # Frequency / Period
    "CAPacitance",                         # Capacitance
    "CONTinuity", "DIODe",                 # Continuity / Diode
    "TEMPerature:RTD", "TEMPerature:THER", # Temperature (RTD / Thermocouple)
]

TEMP_UNITS = ["C", "F", "K"]
TEMP_THERMOCOUPLE_TYPES = ["B", "E", "J", "K", "N", "R", "S", "T"]


# ── Validation ───────────────────────────────────────────────────────────────

def _validate_host(host: str) -> str:
    if not host or len(host) > 253:
        raise ValueError("Invalid host")
    if host.startswith("http://") or host.startswith("https://"):
        raise ValueError("Host should be IP or hostname, not URL")
    return host


def _sanitize_str(text: str, max_len: int = 40) -> str:
    if ";" in text:
        raise ValueError("SCPI delimiter ';' not allowed")
    s = text.replace('"', "'").replace("\n", " ").replace("\r", "")
    if len(s) > max_len:
        raise ValueError(f"String too long ({len(s)} > {max_len})")
    return s or "unnamed"


# ═══════════════════════════════════════════════════════════════════════════════
# Connection Manager
# ═══════════════════════════════════════════════════════════════════════════════
class SDMConnection:
    """Persistent TCP socket to DMM (SCPI port 5024)."""

    def __init__(self) -> None:
        self._sock: Optional[socket.socket] = None
        self._host: str = ""
        self._timeout: float = 10.0

    @property
    def connected(self) -> bool:
        return self._sock is not None

    @property
    def host(self) -> str:
        return self._host

    def connect(self, host: str, timeout: float = 10.0) -> str:
        self._dispose_socket()
        self._host = host
        self._timeout = timeout
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((host, SCPI_PORT))
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock = sock
        banner = self._drain_banner()
        log.info("Connected to SDM at %s:%d", host, SCPI_PORT)
        return f"Connected to {host}:{SCPI_PORT}" + (
            f"\nBanner: {banner}" if banner else ""
        )

    def disconnect(self) -> str:
        if self._sock:
            self._dispose_socket()
            return "Disconnected"
        return "Not connected"

    def send(self, command: str) -> str:
        self._ensure_connected()
        cmd = command.strip()
        full = (cmd + "\n").encode("utf-8")
        log.debug("SEND: %s", cmd)
        self._sock.sendall(full)  # type: ignore[union-attr]
        if "?" in cmd:
            return self._read_response()
        return ""

    def query(self, command: str) -> str:
        if not command.strip().endswith("?"):
            command = command.strip() + "?"
        return self.send(command)

    def safe_query(self, command: str, fallback: str = "N/A") -> str:
        try:
            return self.query(command).strip()
        except Exception:
            return fallback

    def _drain_banner(self) -> str:
        try:
            self._sock.settimeout(0.3)  # type: ignore[union-attr]
            data = self._sock.recv(READ_CHUNK)  # type: ignore[union-attr]
            self._sock.settimeout(self._timeout)  # type: ignore[union-attr]
            return data.decode("utf-8", errors="replace").strip()
        except (socket.timeout, OSError):
            self._sock.settimeout(self._timeout)  # type: ignore[union-attr]
            return ""

    def _read_response(self) -> str:
        sock = self._sock
        sock.settimeout(self._timeout)  # type: ignore[union-attr]
        response = b""
        try:
            while len(response) < MAX_RESPONSE_BYTES:
                chunk = sock.recv(READ_CHUNK)  # type: ignore[union-attr]
                if not chunk:
                    break
                response += chunk
                if b"\n" in chunk:
                    break
                sock.settimeout(0.5)  # type: ignore[union-attr]
        except socket.timeout:
            pass
        finally:
            sock.settimeout(self._timeout)  # type: ignore[union-attr]
        result = response.decode("utf-8", errors="replace").strip()
        log.debug("RECV: %s", result[:200])
        return result

    def _dispose_socket(self) -> None:
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _ensure_connected(self) -> None:
        if not self._sock:
            raise RuntimeError("Not connected. Use 'connect' first.")


conn = SDMConnection()


# ═══════════════════════════════════════════════════════════════════════════════
# Tool schemas
# ═══════════════════════════════════════════════════════════════════════════════

TOOLS: list[dict[str, Any]] = [
    # ── Connection ──────────────────────────────────────────────────────────
    {
        "name": "connect",
        "description": "Connect to DMM via TCP/IP (port 5024). Call FIRST.",
        "schema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "description": "IP address or hostname"},
                "timeout": {"type": "number", "description": "Timeout in seconds (default 10)", "default": 10.0},
            },
            "required": ["host"],
        },
    },
    {
        "name": "disconnect",
        "description": "Disconnect from the DMM.",
        "schema": {"type": "object", "properties": {}},
    },
    {
        "name": "send_command",
        "description": "Send any raw SCPI command. Queries (ending with ?) return response.",
        "schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "SCPI command, e.g. '*IDN?', 'MEASure:VOLTage:DC?'"},
            },
            "required": ["command"],
        },
    },
    {
        "name": "get_id",
        "description": "Get device identity (*IDN?).",
        "schema": {"type": "object", "properties": {}},
    },
    {
        "name": "reset",
        "description": "Factory reset (*RST).",
        "schema": {"type": "object", "properties": {}},
    },
    # ── Measurement ─────────────────────────────────────────────────────────
    {
        "name": "measure",
        "description": "Take a single measurement. Configures function + range, triggers, and reads the value. This is the primary measurement tool.",
        "schema": {
            "type": "object",
            "properties": {
                "function": {
                    "type": "string",
                    "enum": ["VOLT:DC", "VOLT:AC", "CURR:DC", "CURR:AC",
                             "RES", "FRES", "FREQ", "PER", "CAP", "CONT", "DIOD",
                             "TEMP:RTD", "TEMP:THER"],
                    "description": "Measurement function",
                },
                "range": {"type": "number", "description": "Manual range (V/A/Ω/etc). Omit for auto-range."},
                "resolution": {"type": "string",
                               "enum": ["0.1PPM","1PPM","10PPM","100PPM"],
                               "description": "Measurement resolution (PLC-based)"},
                "nplc": {"type": "number", "description": "Integration time in PLC (e.g. 0.5, 1, 10, 100). Lower = faster."},
                "aperture": {"type": "number", "description": "Aperture time in seconds (e.g. 0.02 for 20ms)"},
                "auto_zero": {"type": "boolean", "description": "Enable/disable auto-zero (DCV/DCI/RES only)"},
                "impedance": {"type": "string", "enum": ["10M", "10G"],
                              "description": "Input impedance for DCV (10MΩ or >10GΩ)"},
                "bandwidth": {"type": "string", "enum": ["3", "20", "200"],
                              "description": "AC filter bandwidth in Hz (3Hz slow/stable, 200Hz fast)"},
            },
            "required": ["function"],
        },
    },
    {
        "name": "read_value",
        "description": "Read the current measurement value without changing any settings. Returns the latest reading from the currently configured function.",
        "schema": {"type": "object", "properties": {}},
    },
    {
        "name": "configure_function",
        "description": "Configure measurement function and range without triggering a reading. Use before repeated read_value calls.",
        "schema": {
            "type": "object",
            "properties": {
                "function": {"type": "string",
                             "enum": ["VOLT:DC","VOLT:AC","CURR:DC","CURR:AC",
                                      "RES","FRES","FREQ","PER","CAP","CONT","DIOD",
                                      "TEMP:RTD","TEMP:THER"],
                             "description": "Measurement function"},
                "range": {"type": "number", "description": "Manual range"},
                "auto_range": {"type": "boolean", "description": "Enable auto-range"},
                "nplc": {"type": "number", "description": "Integration time in PLC"},
                "auto_zero": {"type": "boolean", "description": "Auto-zero ON/OFF"},
                "impedance": {"type": "string", "enum": ["10M", "10G"],
                              "description": "DCV input impedance"},
                "bandwidth": {"type": "string", "enum": ["3", "20", "200"],
                              "description": "AC bandwidth filter"},
            },
            "required": ["function"],
        },
    },
    {
        "name": "get_config",
        "description": "Read current measurement configuration: function, range, NPLC, auto-zero, etc.",
        "schema": {"type": "object", "properties": {}},
    },
    # ── Relative / NULL ─────────────────────────────────────────────────────
    {
        "name": "configure_relative",
        "description": "Configure relative (NULL) measurement mode. Stores current reading as reference and displays deviation.",
        "schema": {
            "type": "object",
            "properties": {
                "state": {"type": "boolean", "description": "ON/OFF"},
                "value": {"type": "number", "description": "Manual relative reference value"},
                "auto_value": {"type": "boolean", "description": "Use current reading as reference"},
            },
        },
    },
    # ── Limit Testing ───────────────────────────────────────────────────────
    {
        "name": "configure_limits",
        "description": "Configure limit testing (PASS/FAIL): set upper/lower limits, enable/disable.",
        "schema": {
            "type": "object",
            "properties": {
                "state": {"type": "boolean", "description": "Enable/disable limit testing"},
                "high": {"type": "number", "description": "Upper limit value"},
                "low": {"type": "number", "description": "Lower limit value"},
                "clear": {"type": "boolean", "description": "Clear limit test results"},
            },
        },
    },
    {
        "name": "get_limits",
        "description": "Read current limit test settings and result.",
        "schema": {"type": "object", "properties": {}},
    },
    # ── Statistics / Averaging ──────────────────────────────────────────────
    {
        "name": "configure_statistics",
        "description": "Configure measurement statistics: enable/disable, set average count.",
        "schema": {
            "type": "object",
            "properties": {
                "state": {"type": "boolean", "description": "Enable/disable statistics"},
                "count": {"type": "integer", "description": "Number of readings to average (1-1000)"},
                "clear": {"type": "boolean", "description": "Clear statistics"},
            },
        },
    },
    {
        "name": "get_statistics",
        "description": "Read statistics: average, min, max, stddev, peak-to-peak, count.",
        "schema": {"type": "object", "properties": {}},
    },
    # ── dB/dBm Scaling ──────────────────────────────────────────────────────
    {
        "name": "configure_scale",
        "description": "Configure dB/dBm scaling for ACV or DCV measurements.",
        "schema": {
            "type": "object",
            "properties": {
                "state": {"type": "boolean", "description": "Enable/disable dB/dBm scaling"},
                "function": {"type": "string", "enum": ["DB", "DBM"], "description": "Scale type"},
                "db_reference": {"type": "number", "description": "dB reference voltage"},
                "dbm_reference": {"type": "number", "description": "dBm reference impedance (Ω)"},
            },
        },
    },
    # ── Temperature ─────────────────────────────────────────────────────────
    {
        "name": "configure_temperature",
        "description": "Configure temperature measurement: RTD/thermocouple type, unit, transducer.",
        "schema": {
            "type": "object",
            "properties": {
                "sensor": {"type": "string", "enum": ["RTD", "THER"], "description": "Sensor type"},
                "rtd_type": {"type": "string", "enum": ["PT100", "PT1000"], "description": "RTD probe type"},
                "tc_type": {"type": "string", "enum": TEMP_THERMOCOUPLE_TYPES,
                            "description": "Thermocouple type (B/E/J/K/N/R/S/T)"},
                "unit": {"type": "string", "enum": TEMP_UNITS, "description": "Temperature unit"},
                "ref_source": {"type": "string", "enum": ["INT", "EXT", "MAN"],
                               "description": "Reference junction source"},
                "ref_value": {"type": "number", "description": "Manual reference junction temperature"},
            },
        },
    },
    # ── Trigger ─────────────────────────────────────────────────────────────
    {
        "name": "configure_trigger",
        "description": "Configure measurement trigger: source, slope, delay, count.",
        "schema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "enum": ["IMM", "EXT", "BUS"],
                           "description": "Trigger source: IMMediate, EXTernal, or BUS (software)"},
                "slope": {"type": "string", "enum": ["POS", "NEG"], "description": "External trigger slope"},
                "delay": {"type": "number", "description": "Trigger delay in seconds"},
                "auto_delay": {"type": "boolean", "description": "Auto delay ON/OFF"},
                "count": {"type": "integer", "description": "Number of readings per trigger (1-99999)"},
            },
        },
    },
    {
        "name": "trigger",
        "description": "Send a software trigger (*TRG). Use when trigger source is BUS.",
        "schema": {"type": "object", "properties": {}},
    },
    # ── Reading Memory ──────────────────────────────────────────────────────
    {
        "name": "configure_memory",
        "description": "Configure reading memory: number of points to store.",
        "schema": {
            "type": "object",
            "properties": {
                "points": {"type": "integer", "description": "Number of readings to store in memory"},
                "clear": {"type": "boolean", "description": "Clear reading memory"},
            },
        },
    },
    {
        "name": "get_memory_data",
        "description": "Retrieve all stored readings from memory.",
        "schema": {"type": "object", "properties": {}},
    },
    # ── Histogram ───────────────────────────────────────────────────────────
    {
        "name": "configure_histogram",
        "description": "Configure histogram: enable/disable, range, auto-range, clear.",
        "schema": {
            "type": "object",
            "properties": {
                "state": {"type": "boolean", "description": "Enable/disable histogram"},
                "range": {"type": "number", "description": "Histogram bin range"},
                "auto_range": {"type": "boolean", "description": "Auto range ON/OFF"},
                "points": {"type": "integer", "description": "Number of bins"},
                "clear": {"type": "boolean", "description": "Clear histogram data"},
            },
        },
    },
    {
        "name": "get_histogram",
        "description": "Read histogram data: count, bins, range, all bin values.",
        "schema": {"type": "object", "properties": {}},
    },
    # ── System ──────────────────────────────────────────────────────────────
    {
        "name": "configure_system",
        "description": "Configure system: beeper, continuity threshold.",
        "schema": {
            "type": "object",
            "properties": {
                "beeper": {"type": "boolean", "description": "Enable/disable beeper"},
                "continuity_threshold": {"type": "number",
                                         "description": "Continuity threshold in Ω (0-2000)"},
            },
        },
    },
    {
        "name": "get_network",
        "description": "Read network settings: IP, mask, gateway.",
        "schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_status",
        "description": "Get device status and error queue.",
        "schema": {"type": "object", "properties": {}},
    },
    {
        "name": "quick_snapshot",
        "description": "Quick overview: current function, reading, range, NPLC, statistics summary, limits, relative state.",
        "schema": {"type": "object", "properties": {}},
    },
]


# ═══════════════════════════════════════════════════════════════════════════════
# Handlers
# ═══════════════════════════════════════════════════════════════════════════════

def h_connect(args: dict[str, Any]) -> str:
    host = _validate_host(args["host"])
    return conn.connect(host, args.get("timeout", 10.0))


def h_disconnect(args: dict[str, Any]) -> str:
    return conn.disconnect()


def h_send_command(args: dict[str, Any]) -> str:
    return conn.send(args["command"])


def h_get_id(args: dict[str, Any]) -> str:
    return conn.query("*IDN?")


def h_reset(args: dict[str, Any]) -> str:
    conn.send("*RST")
    time.sleep(2)
    return "Reset complete (*RST)"


# ── Measurement ─────────────────────────────────────────────────────────────

def h_measure(args: dict[str, Any]) -> str:
    func = args["function"]
    lines: list[str] = [f"Measuring {func}..."]

    # Configure function
    conn.send(f":CONFigure:{func}")

    # Range
    if "range" in args:
        conn.send(f":{_func_path(func)}:RANGe {args['range']}")
        lines.append(f"Range: {args['range']} (manual)")

    # Resolution / NPLC / aperture
    if "resolution" in args:
        conn.send(f":{_func_path(func)}:RESolution {args['resolution']}")
        lines.append(f"Resolution: {args['resolution']}")
    if "nplc" in args:
        conn.send(f":{_func_path(func)}:NPLC {args['nplc']}")
        lines.append(f"NPLC: {args['nplc']}")
    if "aperture" in args:
        conn.send(f":{_func_path(func)}:APERture {args['aperture']}")
        lines.append(f"Aperture: {args['aperture']}s")

    # Auto-zero
    if "auto_zero" in args:
        val = "ON" if args["auto_zero"] else "OFF"
        conn.send(f":{_func_path(func)}:AZ {val}")
        lines.append(f"Auto-Zero: {val}")

    # Impedance (DCV only)
    if "impedance" in args:
        conn.send(f":{_func_path(func)}:IMPedance {args['impedance']}")
        lines.append(f"Impedance: {args['impedance']}Ω")

    # Bandwidth (ACV only)
    if "bandwidth" in args:
        conn.send(f":{_func_path(func)}:BANDwidth {args['bandwidth']}")
        lines.append(f"Bandwidth: {args['bandwidth']}Hz")

    # Trigger and read
    value = conn.query(":READ?")
    lines.append(f"\n>>> {value}")

    return "\n".join(lines)


def h_read_value(args: dict[str, Any]) -> str:
    value = conn.query(":FETCh?")
    return f"Reading: {value}"


def h_configure_function(args: dict[str, Any]) -> str:
    func = args["function"]
    path = _func_path(func)
    lines: list[str] = [f"Configured: {func}"]

    conn.send(f":CONFigure:{func}")

    if "range" in args:
        conn.send(f":{path}:RANGe {args['range']}")
        lines.append(f"Range: {args['range']}")
    if "auto_range" in args:
        val = "ON" if args["auto_range"] else "OFF"
        conn.send(f":{path}:RANGe:AUTO {val}")
        lines.append(f"Auto-Range: {val}")
    if "nplc" in args:
        conn.send(f":{path}:NPLC {args['nplc']}")
        lines.append(f"NPLC: {args['nplc']}")
    if "auto_zero" in args:
        val = "ON" if args["auto_zero"] else "OFF"
        conn.send(f":{path}:AZ {val}")
        lines.append(f"Auto-Zero: {val}")
    if "impedance" in args:
        conn.send(f":{path}:IMPedance {args['impedance']}")
        lines.append(f"Impedance: {args['impedance']}")
    if "bandwidth" in args:
        conn.send(f":{path}:BANDwidth {args['bandwidth']}")
        lines.append(f"Bandwidth: {args['bandwidth']}Hz")

    return "\n".join(lines)


def h_get_config(args: dict[str, Any]) -> str:
    func = conn.safe_query(":FUNCtion?")
    return (
        f"Current Configuration:\n"
        f"  Function: {func}\n"
        f"  Range: {conn.safe_query(':SENSe:{func}:RANGe?')}\n"
        f"  Auto-Range: {conn.safe_query(':SENSe:{func}:RANGe:AUTO?')}\n"
        f"  NPLC: {conn.safe_query(':SENSe:{func}:NPLC?')}\n"
        f"  Auto-Zero: {conn.safe_query(':SENSe:{func}:AZ?')}"
    ) if func and func != "N/A" else "Could not read configuration"


def _func_path(full: str) -> str:
    """Map 'VOLT:DC' → 'SENSe:VOLTage:DC' for range/NPLC/etc."""
    mapping = {
        "VOLT:DC": "SENSe:VOLTage:DC",
        "VOLT:AC": "SENSe:VOLTage:AC",
        "CURR:DC": "SENSe:CURRent:DC",
        "CURR:AC": "SENSe:CURRent:AC",
        "RES": "SENSe:RESistance",
        "FRES": "SENSe:FRESistance",
        "FREQ": "SENSe:FREQuency",
        "PER": "SENSe:PERiod",
        "CAP": "SENSe:CAPacitance",
        "CONT": "SENSe:CONTinuity",
        "DIOD": "SENSe:DIODe",
        "TEMP:RTD": "SENSe:TEMPerature:RTD",
        "TEMP:THER": "SENSe:TEMPerature:THER",
    }
    return mapping.get(full, full)


# ── Relative ────────────────────────────────────────────────────────────────

def h_configure_relative(args: dict[str, Any]) -> str:
    lines: list[str] = []
    if "state" in args:
        val = "ON" if args["state"] else "OFF"
        conn.send(f":CALCulate:NULL:STATe {val}")
        lines.append(f"Relative: {val}")
    if "value" in args:
        conn.send(f":CALCulate:NULL:VALue {args['value']}")
        lines.append(f"Ref Value: {args['value']}")
    if "auto_value" in args:
        val = "ON" if args["auto_value"] else "OFF"
        conn.send(f":CALCulate:NULL:VALue:AUTO {val}")
        lines.append(f"Auto Ref: {val}")
    return "Relative (NULL):\n" + "\n".join(f"  - {l}" for l in lines)


# ── Limits ──────────────────────────────────────────────────────────────────

def h_configure_limits(args: dict[str, Any]) -> str:
    lines: list[str] = []
    if "state" in args:
        val = "ON" if args["state"] else "OFF"
        conn.send(f":CALCulate:LIMit:STATe {val}")
        lines.append(f"Limits: {val}")
    if "high" in args:
        conn.send(f":CALCulate:LIMit:UPPer {args['high']}")
        lines.append(f"Upper: {args['high']}")
    if "low" in args:
        conn.send(f":CALCulate:LIMit:LOWer {args['low']}")
        lines.append(f"Lower: {args['low']}")
    if "clear" in args:
        conn.send(":CALCulate:LIMit:CLEar")
        lines.append("Cleared")
    return "Limit Testing:\n" + "\n".join(f"  - {l}" for l in lines)


def h_get_limits(args: dict[str, Any]) -> str:
    return (
        f"Limits:\n"
        f"  State: {conn.safe_query(':CALCulate:LIMit:STATe?')}\n"
        f"  Upper: {conn.safe_query(':CALCulate:LIMit:UPPer?')}\n"
        f"  Lower: {conn.safe_query(':CALCulate:LIMit:LOWer?')}"
    )


# ── Statistics ──────────────────────────────────────────────────────────────

def h_configure_statistics(args: dict[str, Any]) -> str:
    lines: list[str] = []
    if "state" in args:
        val = "ON" if args["state"] else "OFF"
        conn.send(f":CALCulate:AVERage:STATe {val}")
        lines.append(f"Statistics: {val}")
    if "count" in args:
        conn.send(f":CALCulate:AVERage:COUNt {args['count']}")
        lines.append(f"Count: {args['count']}")
    if "clear" in args:
        conn.send(":CALCulate:AVERage:CLEar")
        lines.append("Cleared")
    return "Statistics:\n" + "\n".join(f"  - {l}" for l in lines)


def h_get_statistics(args: dict[str, Any]) -> str:
    return (
        f"Statistics:\n"
        f"  State: {conn.safe_query(':CALCulate:AVERage:STATe?')}\n"
        f"  Count: {conn.safe_query(':CALCulate:AVERage:COUNt?')}\n"
        f"  Average: {conn.safe_query(':CALCulate:AVERage:AVERage?')}\n"
        f"  Min: {conn.safe_query(':CALCulate:AVERage:MINimum?')}\n"
        f"  Max: {conn.safe_query(':CALCulate:AVERage:MAXimum?')}\n"
        f"  StdDev: {conn.safe_query(':CALCulate:AVERage:SDEViation?')}\n"
        f"  Pk-Pk: {conn.safe_query(':CALCulate:AVERage:PTPeak?')}"
    )


# ── Scale ───────────────────────────────────────────────────────────────────

def h_configure_scale(args: dict[str, Any]) -> str:
    lines: list[str] = []
    if "state" in args:
        val = "ON" if args["state"] else "OFF"
        conn.send(f":CALCulate:SCALe:STATe {val}")
        lines.append(f"Scale: {val}")
    if "function" in args:
        conn.send(f":CALCulate:SCALe:FUNCtion {args['function']}")
        lines.append(f"Function: {args['function']}")
    if "db_reference" in args:
        conn.send(f":CALCulate:SCALe:DB:REFerence {args['db_reference']}")
        lines.append(f"dB Ref: {args['db_reference']}V")
    if "dbm_reference" in args:
        conn.send(f":CALCulate:SCALe:DBM:REFerence {args['dbm_reference']}")
        lines.append(f"dBm Ref: {args['dbm_reference']}Ω")
    return "Scale:\n" + "\n".join(f"  - {l}" for l in lines)


# ── Temperature ─────────────────────────────────────────────────────────────

def h_configure_temperature(args: dict[str, Any]) -> str:
    lines: list[str] = []
    if "sensor" in args:
        conn.send(f":CONFigure:TEMPerature {args['sensor']}")
        lines.append(f"Sensor: {args['sensor']}")
    if "rtd_type" in args:
        conn.send(f":SENSe:TEMPerature:RTD {args['rtd_type']}")
        lines.append(f"RTD: {args['rtd_type']}")
    if "tc_type" in args:
        conn.send(f":SENSe:TEMPerature:THER {args['tc_type']}")
        lines.append(f"TC Type: {args['tc_type']}")
    if "unit" in args:
        conn.send(f":SENSe:TEMPerature:UNIT {args['unit']}")
        lines.append(f"Unit: {args['unit']}")
    if "ref_source" in args:
        conn.send(f":SENSe:TEMPerature:REFerence:SOURce {args['ref_source']}")
        lines.append(f"Ref Source: {args['ref_source']}")
    if "ref_value" in args:
        conn.send(f":SENSe:TEMPerature:REFerence:VALue {args['ref_value']}")
        lines.append(f"Ref Value: {args['ref_value']}")
    return "Temperature:\n" + "\n".join(f"  - {l}" for l in lines)


# ── Trigger ─────────────────────────────────────────────────────────────────

def h_configure_trigger(args: dict[str, Any]) -> str:
    lines: list[str] = []
    if "source" in args:
        conn.send(f":TRIGger:SOURce {args['source']}")
        lines.append(f"Source: {args['source']}")
    if "slope" in args:
        conn.send(f":TRIGger:SLOPe {args['slope']}")
        lines.append(f"Slope: {args['slope']}")
    if "delay" in args:
        conn.send(f":TRIGger:DELay {args['delay']}")
        lines.append(f"Delay: {args['delay']}s")
    if "auto_delay" in args:
        val = "ON" if args["auto_delay"] else "OFF"
        conn.send(f":TRIGger:DELay:AUTO {val}")
        lines.append(f"Auto Delay: {val}")
    if "count" in args:
        conn.send(f":SAMPle:COUNt {args['count']}")
        lines.append(f"Count: {args['count']}")
    return "Trigger:\n" + "\n".join(f"  - {l}" for l in lines)


def h_trigger(args: dict[str, Any]) -> str:
    conn.send("*TRG")
    return "Trigger sent"


# ── Memory ──────────────────────────────────────────────────────────────────

def h_configure_memory(args: dict[str, Any]) -> str:
    lines: list[str] = []
    if "points" in args:
        conn.send(f":DATA:POINts {args['points']}")
        lines.append(f"Points: {args['points']}")
    if "clear" in args:
        conn.send(":DATA:REMove")
        lines.append("Memory cleared")
    return "Memory:\n" + "\n".join(f"  - {l}" for l in lines)


def h_get_memory_data(args: dict[str, Any]) -> str:
    count = conn.safe_query(":DATA:POINts?", "0")
    if count == "0":
        return "No readings in memory"
    data = conn.safe_query(":DATA:READ?")
    return f"Memory Data ({count} points):\n{data}"


# ── Histogram ───────────────────────────────────────────────────────────────

def h_configure_histogram(args: dict[str, Any]) -> str:
    lines: list[str] = []
    if "state" in args:
        val = "ON" if args["state"] else "OFF"
        conn.send(f":CALCulate:TRANsform:HISTogram:STATe {val}")
        lines.append(f"Histogram: {val}")
    if "range" in args:
        conn.send(f":CALCulate:TRANsform:HISTogram:RANGe {args['range']}")
        lines.append(f"Range: {args['range']}")
    if "auto_range" in args:
        val = "ON" if args["auto_range"] else "OFF"
        conn.send(f":CALCulate:TRANsform:HISTogram:RANGe:AUTO {val}")
        lines.append(f"Auto Range: {val}")
    if "points" in args:
        conn.send(f":CALCulate:TRANsform:HISTogram:POINts {args['points']}")
        lines.append(f"Bins: {args['points']}")
    if "clear" in args:
        conn.send(":CALCulate:TRANsform:HISTogram:CLEar")
        lines.append("Cleared")
    return "Histogram:\n" + "\n".join(f"  - {l}" for l in lines)


def h_get_histogram(args: dict[str, Any]) -> str:
    return (
        f"Histogram:\n"
        f"  State: {conn.safe_query(':CALCulate:TRANsform:HISTogram:STATe?')}\n"
        f"  Count: {conn.safe_query(':CALCulate:TRANsform:HISTogram:COUNt?')}\n"
        f"  Range: {conn.safe_query(':CALCulate:TRANsform:HISTogram:RANGe?')}\n"
        f"  Bins: {conn.safe_query(':CALCulate:TRANsform:HISTogram:POINts?')}\n"
        f"  Data: {conn.safe_query(':CALCulate:TRANsform:HISTogram:ALL?')[:500]}"
    )


# ── System ──────────────────────────────────────────────────────────────────

def h_configure_system(args: dict[str, Any]) -> str:
    lines: list[str] = []
    if "beeper" in args:
        val = "ON" if args["beeper"] else "OFF"
        conn.send(f":SYSTem:BEEPer:STATe {val}")
        lines.append(f"Beeper: {val}")
    if "continuity_threshold" in args:
        conn.send(f":SENSe:CONTinuity:THReshold:VALue {args['continuity_threshold']}")
        lines.append(f"Continuity Threshold: {args['continuity_threshold']}Ω")
    return "System:\n" + "\n".join(f"  - {l}" for l in lines)


def h_get_network(args: dict[str, Any]) -> str:
    return (
        f"Network:\n"
        f"  IP: {conn.safe_query(':SYSTem:COMMunicate:LAN:IPADdress?')}\n"
        f"  Mask: {conn.safe_query(':SYSTem:COMMunicate:LAN:SMASk?')}\n"
        f"  Gateway: {conn.safe_query(':SYSTem:COMMunicate:LAN:GATeway?')}"
    )


def h_get_status(args: dict[str, Any]) -> str:
    return (
        f"Device: {conn.safe_query('*IDN?')}\n"
        f"Error: {conn.safe_query(':SYSTem:ERRor?')}\n"
        f"ESR: {conn.safe_query('*ESR?')}"
    )


def h_quick_snapshot(args: dict[str, Any]) -> str:
    lines = ["=== SDM Quick Snapshot ===", ""]
    lines.append(f"Device: {conn.safe_query('*IDN?', 'Unknown')}")
    lines.append(f"IP: {conn.host}")
    lines.append("")

    func = conn.safe_query(":FUNCtion?", "?")
    reading = conn.safe_query(":FETCh?", "?")
    # func is the long-form name from :FUNCtion? (e.g. "VOLTage:DC")
    # Build SENSe path directly — do NOT use _func_path which expects short form
    nplc = conn.safe_query(f":SENSe:{func}:NPLC?", "?")
    az = conn.safe_query(f":SENSe:{func}:AZ?", "?")

    lines.append(f"Function: {func}")
    lines.append(f"Reading: {reading}")
    lines.append(f"NPLC: {nplc} | Auto-Zero: {az}")

    # Limits
    lim_state = conn.safe_query(":CALCulate:LIMit:STATe?", "OFF")
    lines.append(f"Limits: {lim_state}")

    # Relative
    rel_state = conn.safe_query(":CALCulate:NULL:STATe?", "OFF")
    lines.append(f"Relative (NULL): {rel_state}")

    # Statistics summary
    avg_state = conn.safe_query(":CALCulate:AVERage:STATe?", "OFF")
    if avg_state.upper() == "ON":
        avg_val = conn.safe_query(":CALCulate:AVERage:AVERage?", "?")
        lines.append(f"Statistics: ON | Average: {avg_val}")
    else:
        lines.append("Statistics: OFF")

    return "\n".join(lines)


# ═══════════════════════════════════════════════════════════════════════════════
# Dispatch
# ═══════════════════════════════════════════════════════════════════════════════

HANDLERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "connect": h_connect,
    "disconnect": h_disconnect,
    "send_command": h_send_command,
    "get_id": h_get_id,
    "reset": h_reset,
    "measure": h_measure,
    "read_value": h_read_value,
    "configure_function": h_configure_function,
    "get_config": h_get_config,
    "configure_relative": h_configure_relative,
    "configure_limits": h_configure_limits,
    "get_limits": h_get_limits,
    "configure_statistics": h_configure_statistics,
    "get_statistics": h_get_statistics,
    "configure_scale": h_configure_scale,
    "configure_temperature": h_configure_temperature,
    "configure_trigger": h_configure_trigger,
    "trigger": h_trigger,
    "configure_memory": h_configure_memory,
    "get_memory_data": h_get_memory_data,
    "configure_histogram": h_configure_histogram,
    "get_histogram": h_get_histogram,
    "configure_system": h_configure_system,
    "get_network": h_get_network,
    "get_status": h_get_status,
    "quick_snapshot": h_quick_snapshot,
}

# ═══════════════════════════════════════════════════════════════════════════════
# MCP Server
# ═══════════════════════════════════════════════════════════════════════════════

app = Server("sdm-mcp")


@app.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(name=t["name"], description=t["description"], inputSchema=t["schema"])
        for t in TOOLS
    ]


@app.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    handler = HANDLERS.get(name)
    if handler is None:
        return [TextContent(type="text", text=f"ERROR: Unknown tool '{name}'")]
    try:
        result = handler(arguments)
        return [TextContent(type="text", text=str(result))]
    except Exception as e:
        log.error("Tool '%s' failed: %s", name, e, exc_info=True)
        return [TextContent(type="text", text=f"ERROR [{name}]: {e}")]


async def main() -> None:
    log.info("Starting SDM MCP Server (Siglent SDM3055X-E)")
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
