#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A1 坐标回读探测：info.get_version + M114（含 user_id）+ 全量消息打印"""
import json
import ssl
import time

import paho.mqtt.client as mqtt

HOST, PORT, CODE = "192.168.1.100", 8883, "YOUR_ACCESS_CODE"   # 打印机 IP / LAN 访问码
SN = "YOUR_PRINTER_SN"                                          # 打印机序列号
T0 = time.time()
seq = 0
client = None


def now():
    return time.time() - T0


def send(obj):
    global seq
    seq += 1
    if "print" in obj or "pushing" in obj or "info" in obj:
        obj[list(obj.keys())[0]]["sequence_id"] = str(seq)
    client.publish(f"device/{SN}/request", json.dumps(obj))
    print(f"{now():6.1f}s SEND {json.dumps(obj, ensure_ascii=False)}")


def on_connect(c, u, f, rc, p=None):
    print(f"{now():6.1f}s CONNECT {rc}")
    c.subscribe(f"device/{SN}/report", qos=0)


mc_count = 0


def on_message(c, u, m):
    global mc_count
    raw = m.payload.decode("utf-8", "replace")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        print(f"{now():6.1f}s RAW {raw[:500]}")
        return
    if "mc_print" in data:
        mc_count += 1
        print(f"{now():6.1f}s MC_PRINT {json.dumps(data['mc_print'], ensure_ascii=False)[:800]}")
    elif "print" in data:
        p = data["print"]
        if p.get("command") in ("gcode_line", "push_status"):
            print(f"{now():6.1f}s PRINT {json.dumps(p, ensure_ascii=False)[:600]}")
        else:
            print(f"{now():6.1f}s PRINT-OTHER {json.dumps(p, ensure_ascii=False)[:600]}")
    else:
        print(f"{now():6.1f}s MSG {json.dumps(data, ensure_ascii=False)[:800]}")


client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="posprobe",
                     reconnect_on_failure=False)
client.username_pw_set("bblp", CODE)
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE
client.tls_set_context(ctx)
client.tls_insecure_set(True)
client.on_connect, client.on_message = on_connect, on_message
client.connect(HOST, PORT, 30)
client.loop_start()
time.sleep(2)

print("--- info.get_version ---")
send({"info": {"command": "get_version"}})
time.sleep(2)

print("--- M114 (带 user_id) ---")
send({"print": {"command": "gcode_line", "param": "M114", "user_id": "1"}})
time.sleep(12)

print("--- M114 + M400 + M114 ---")
send({"print": {"command": "gcode_line", "param": "M114\nM400\nM114"}})
time.sleep(15)

print(f"--- 结束：mc_print 消息数 = {mc_count} ---")
client.loop_stop()
client.disconnect()
