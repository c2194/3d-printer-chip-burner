#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实测：A1 在 gcode_line 慢速运动期间，MQTT 上报里有没有“运动中/到位”信息"""
import json
import ssl
import time

import paho.mqtt.client as mqtt

HOST, PORT, CODE = "192.168.1.100", 8883, "YOUR_ACCESS_CODE"   # 打印机 IP / LAN 访问码
SN = "YOUR_PRINTER_SN"                                          # 打印机序列号

T0 = time.time()
last = {}
seq = 0
motion_window = [False]
msg_count = [0]


def now():
    return time.time() - T0


def send(c, obj):
    global seq
    seq += 1
    obj["sequence_id"] = str(seq)
    topic = f"device/{SN}/request"
    c.publish(topic, json.dumps(obj), qos=0)
    print(f"{now():6.1f}s SEND {obj}")


BIG = {"ams", "vt_tray", "hms", "xcam", "upgrade_state", "lights_report",
       "ipcam", "online", "stg", "filament", "ams_status", "s_obj"}


def on_connect(c, u, f, rc, p=None):
    print(f"{now():6.1f}s CONNECT {rc}")
    c.subscribe(f"device/{SN}/report", qos=0)


def on_message(c, u, m):
    msg_count[0] += 1
    data = json.loads(m.payload.decode("utf-8", "replace"))
    p = data.get("print")
    if not isinstance(p, dict):
        print(f"{now():6.1f}s MSG keys={list(data.keys())} raw={str(data)[:160]}")
        return
    changed = {}
    for k, v in p.items():
        if k in BIG:
            continue
        if last.get(k) != v:
            changed[k] = v
            last[k] = v
    if changed:
        tag = "运动中" if motion_window[0] else "静止"
        print(f"{now():6.1f}s [{tag}] CHG {changed}")


c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="motionprobe",
                reconnect_on_failure=False)
c.username_pw_set("bblp", CODE)
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE
c.tls_set_context(ctx)
c.tls_insecure_set(True)
c.on_connect, c.on_message = on_connect, on_message
c.connect(HOST, PORT, 30)
c.loop_start()
time.sleep(2)

print("--- 基线 pushall ---")
send(c, {"pushing": {"command": "pushall", "version": 1, "push_target": 1}})
time.sleep(2)

print("--- 开始慢速运动 X100 -> X0 @F300 (约20s) ---")
motion_window[0] = True
motion_t0 = time.time()
send(c, {"print": {"command": "gcode_line", "param": "G1 X0 F300"}})
while time.time() - motion_t0 < 26:
    time.sleep(0.5)
motion_window[0] = False
motion_elapsed = time.time() - motion_t0
print(f"--- 运动窗口结束（{motion_elapsed:.1f}s），期间共收到 {msg_count[0]} 条消息 ---")

print("--- 回位 X0 -> X100 @F3000 ---")
send(c, {"print": {"command": "gcode_line", "param": "G1 X100 F3000"}})
time.sleep(5)

print(f"--- 总计收到 {msg_count[0]} 条消息 ---")
c.loop_stop()
c.disconnect()
