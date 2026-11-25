# -*- coding: utf-8 -*-
"""
A1 全量状态快照 dump
- 连接 -> pushall -> 抓取完整 push_status 报文
- 存盘 dump.json
- 打印所有顶层字段名（排序），用于确认是否存在坐标类字段
"""
import json
import ssl
import time
import sys

import paho.mqtt.client as mqtt

HOST = "192.168.1.100"      # 改成你的打印机 IP
PORT = 8883
CODE = "YOUR_ACCESS_CODE"   # LAN 访问码
SN = "YOUR_PRINTER_SN"      # 打印机序列号

full = {}
got_pushall = False


def on_connect(c, u, flags, rc, props=None):
    print("CONNECT rc=", rc)
    c.subscribe(f"device/{SN}/report", qos=0)
    c.publish(f"device/{SN}/request",
              json.dumps({"pushing": {"sequence_id": "1", "command": "pushall", "version": 1, "push_target": 1}}))


def on_message(c, u, msg):
    global got_pushall
    try:
        j = json.loads(msg.payload.decode("utf-8", "ignore"))
    except Exception:
        return
    p = j.get("print")
    if isinstance(p, dict):
        full.update(p)
        if "nozzle_temper" in p or "wifi_signal" in p:
            got_pushall = True


def main():
    cli = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="dumper")
    cli.username_pw_set("bblp", CODE)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    cli.tls_set_context(ctx)
    cli.on_connect = on_connect
    cli.on_message = on_message
    cli.connect(HOST, PORT, 20)
    cli.loop_start()

    t0 = time.time()
    while time.time() - t0 < 8:
        time.sleep(0.2)

    cli.loop_stop()
    cli.disconnect()

    if not full:
        print("!! 没收到任何 print 报文")
        return

    with open("dump.json", "w", encoding="utf-8") as f:
        json.dump(full, f, indent=2, ensure_ascii=False, sort_keys=True)

    keys = sorted(full.keys())
    print("字段总数 =", len(keys))
    for k in keys:
        v = full[k]
        s = json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v
        if len(s) > 60:
            s = s[:60] + "..."
        print(f"  {k:28s} = {s}")

    # 关键词筛查
    print("\n--- 关键词筛查 ---")
    for kw in ("x", "y", "z", "pos", "coord", "axis", "home", "locat", "move"):
        hit = [k for k in keys if kw in k.lower()]
        print(f"  '{kw}' -> {hit}")


if __name__ == "__main__":
    main()
