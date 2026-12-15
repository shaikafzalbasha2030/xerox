#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
make_qr.py — generates the two QR codes the shop needs:

1. shop_qr.png         the QR printed on the counter — opens the order page
                       (frontend.public_url from config.json)
2. template/upi_qr.png the PAYMENT QR shown to customers inside the order page
                       (shop.upi_id from config.json)

Usage:
    python make_qr.py                     # uses config.json
    python make_qr.py --url http://192.168.1.20:5000/   # override shop QR target
"""
import argparse
import json
import socket
from pathlib import Path

import qrcode

BASE = Path(__file__).resolve().parent


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def make_qr(data, out_path, box_size=10):
    img = qrcode.make(data, box_size=box_size, border=2)
    img.save(out_path)
    print(f"  wrote {out_path}  ({data[:60]}{'…' if len(data) > 60 else ''})")


def main():
    ap = argparse.ArgumentParser(description="Generate shop + UPI QR codes")
    ap.add_argument("--config", default=str(BASE / "config.json"))
    ap.add_argument("--url", help="override the URL the shop QR points to")
    args = ap.parse_args()

    cfg_path = args.config if Path(args.config).exists() else BASE / "config.example.json"
    with open(cfg_path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)

    shop = cfg.get("shop", {})
    frontend_url = args.url or cfg.get("frontend", {}).get("public_url") or \
        f"http://{lan_ip()}:5000/"

    print(f"Generating QR codes (config: {cfg_path})")
    make_qr(frontend_url, BASE / "shop_qr.png")

    upi_id = str(shop.get("upi_id") or "").strip()
    if not upi_id or "@" not in upi_id:
        print("  ! shop.upi_id missing/invalid in config.json - "
              "template/upi_qr.png NOT generated (order page will show the UPI ID as text)")
        return
    payee = shop.get("payee_name") or shop.get("name") or "Xerox Shop"
    upi_data = f"upi://pay?pa={upi_id}&pn={payee}&cu=INR"
    make_qr(upi_data, BASE / "template" / "upi_qr.png")
    print("\nDone. Print shop_qr.png and keep it on the counter.")


if __name__ == "__main__":
    main()
