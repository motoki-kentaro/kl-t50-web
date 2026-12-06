"""KL-T50 USB operations — run with the ble-venv python (pyusb) under sudo.

Usage:
  printer.py cassette
      -> prints one JSON line: {"connected": bool, "signature": "0x87"|null, "tape_mm": 18|null}
  printer.py print <raster.bin> <signature_hex> <label_payload2_hex> <width_mode_hex>
      -> runs the full print session; exit 0 on success.

Protocol: KL-M20 dialect per Karin-Lab's reverse engineering, verified on
the KL-T50 (VID 0x07cf, PID 0x4111) on 2026-11-27.
"""
import json
import sys
import time

import usb.core
import usb.util

VID, PID = 0x07CF, 0x4111
EP_OUT, EP_IN = 0x01, 0x82

SIG_TO_MM = {0x81: 6, 0x85: 9, 0x83: 12, 0x87: 18, 0x86: 24}


def command16(opcode: int, payload: bytes = b"") -> bytes:
    packet = bytearray(16)
    packet[0] = 0x02
    packet[1] = opcode
    packet[2] = len(payload)
    packet[4 : 4 + len(payload)] = payload
    return bytes(packet)


def open_device():
    dev = usb.core.find(idVendor=VID, idProduct=PID)
    if dev is None:
        return None
    try:
        if dev.is_kernel_driver_active(0):
            dev.detach_kernel_driver(0)
    except Exception:
        pass
    dev.set_configuration()
    usb.util.claim_interface(dev, 0)
    return dev


def close_device(dev):
    try:
        usb.util.release_interface(dev, 0)
    finally:
        usb.util.dispose_resources(dev)


def read_resp(dev, timeout=3000):
    try:
        return bytes(dev.read(EP_IN, 64, timeout=timeout))
    except usb.core.USBError:
        return None


def cassette():
    dev = open_device()
    if dev is None:
        print(json.dumps({"connected": False, "signature": None, "tape_mm": None}))
        return 0
    try:
        dev.write(EP_OUT, command16(0x1A), timeout=5000)
        resp = read_resp(dev)
        sig = None
        if resp and len(resp) >= 5 and resp[0] == 0x02 and resp[1] == 0x80:
            sig = resp[4]
            if sig == 0x00:
                # 0x00 = no cassette identified (cover open or no cassette;
                # the two are indistinguishable via GET_TAPE_SIZE)
                sig = None
        print(
            json.dumps(
                {
                    "connected": True,
                    "signature": (f"0x{sig:02x}" if sig is not None else None),
                    "tape_mm": SIG_TO_MM.get(sig) if sig is not None else None,
                }
            )
        )
        return 0
    finally:
        close_device(dev)


class Printer:
    def __init__(self, dev):
        self.dev = dev

    def send_cmd(self, name, opcode, payload=b""):
        self.dev.write(EP_OUT, command16(opcode, payload), timeout=5000)
        resp = read_resp(self.dev)
        print(f"{name}: resp: {resp.hex(' ') if resp else '(none)'}")
        time.sleep(0.08)

    def send_raw(self, name, byte):
        self.dev.write(EP_OUT, bytes([byte]), timeout=5000)
        resp = read_resp(self.dev)
        print(f"{name}: raw 0x{byte:02x}, resp: {resp.hex(' ') if resp else '(none)'}")
        time.sleep(0.08)

    def send_raster(self, payload):
        sent = 0
        for i in range(0, len(payload), 60):
            chunk = payload[i : i + 60]
            pkt = bytes([0x02, 0xFE, len(chunk), 0x00]) + chunk
            self.dev.write(EP_OUT, pkt, timeout=5000)
            resp = read_resp(self.dev)
            if resp is None:
                # Long labels: the printer's ACK can lag while it prints.
                # Retry the read a few times before giving up.
                for _ in range(3):
                    resp = read_resp(self.dev, timeout=8000)
                    if resp is not None:
                        break
            sent += 1
            if resp is None:
                print(f"raster pkt {sent}: NO RESPONSE - aborting")
                return False
        print(f"raster: {sent} packets ({len(payload)} bytes) all answered")
        return True


def do_print(raster_path, signature, payload2, width_mode):
    with open(raster_path, "rb") as f:
        payload = f.read()
    dev = open_device()
    if dev is None:
        print("device not found")
        return 1
    p = Printer(dev)
    try:
        p.send_cmd("MODEL_INFO", 0x82)
        p.send_cmd("SET_LABEL_SIZE", 0x17, bytes([signature, payload2]))
        p.send_cmd("INIT_01", 0x01)
        p.send_cmd("INIT_1C", 0x1C, bytes([0x01]))
        p.send_cmd("INIT_0D", 0x0D, bytes([0x40]))
        p.send_cmd("SET_PRINT_CONFIG", 0x09, bytes([width_mode, 0x00, 0xFF, 0xFF, 0x00, 0x00]))
        p.send_cmd("SET_CUT_MODE normal", 0x19, bytes([0x01]))
        if not p.send_raster(payload):
            print("ABORT before end/feed/cut")
            return 1
        p.send_cmd("END_LABEL", 0x04)
        p.send_raw("MOVE_TAPE", 0x0C)
        p.send_cmd("FEED", 0x1B, bytes([0x15]))
        time.sleep(0.5)
        p.send_raw("FINAL_FULL_CUT", 0x07)
        time.sleep(1.0)
        resp = read_resp(p.dev, timeout=2000)
        print(f"final resp check: {resp.hex(' ') if resp else '(none)'}")
    finally:
        close_device(dev)
    print("sequence complete")
    return 0


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "cassette":
        return cassette()
    if len(sys.argv) == 6 and sys.argv[1] == "print":
        return do_print(
            sys.argv[2],
            int(sys.argv[3], 16),
            int(sys.argv[4], 16),
            int(sys.argv[5], 16),
        )
    print(__doc__)
    return 2


sys.exit(main())
