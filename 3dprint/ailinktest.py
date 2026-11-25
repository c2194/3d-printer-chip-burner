#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bambu Lab A1 局域网 MQTT 连接测试（电脑端）

用法：
  python ailinktest.py                       # 用默认 IP/访问码，自动试 1883 -> 8883(TLS)
  python ailinktest.py --host 192.168.1.100 --code <访问码>
  python ailinktest.py --port 1883 --wait 15
  python ailinktest.py --gcode "G28"         # 状态确认 IDLE 后，下发一行/多行 G-code
  python ailinktest.py --gcode "G28\\nG1 X100 Y100 Z20 F6000" --force
  python ailinktest.py --dump                # 打印收到的完整 JSON

依赖：
  pip install paho-mqtt
"""

import argparse
import json
import re
import socket
import ssl
import sys
import threading
import time

try:
    import paho.mqtt.client as mqtt
except ImportError:
    print("缺少 paho-mqtt：pip install paho-mqtt")
    sys.exit(2)

DEFAULT_HOST = "192.168.1.100"      # 改成你的打印机 IP
DEFAULT_CODE = "YOUR_ACCESS_CODE"   # 打印机屏幕「网络」里的 LAN 访问码
DEFAULT_SN = "YOUR_PRINTER_SN"      # 打印机序列号（A1: 039...），可在 Bambu Studio 设备页查看
USERNAME = "bblp"

SN_RE = re.compile(r"^device/([^/]+)/report$")


def make_client(client_id="ailinktest", use_tls=False, code=DEFAULT_CODE):
    """兼容 paho-mqtt 1.x / 2.x 创建客户端"""
    try:
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id,
                        reconnect_on_failure=False)
    except (AttributeError, TypeError):
        c = mqtt.Client(client_id=client_id, reconnect_on_failure=False)

    c.username_pw_set(USERNAME, code)
    if use_tls:
        c.tls_set(cert_reqs=ssl.CERT_NONE)
        c.tls_insecure_set(True)   # 打印机是自签证书
    return c


def tcp_check(host, port, timeout=3.0):
    """先做一次 TCP 探测，给出更清楚的报错"""
    try:
        s = socket.create_connection((host, port), timeout=timeout)
        s.close()
        return True, "OK"
    except OSError as e:
        return False, f"{type(e).__name__}: {e}"


def connect_once(host, port, code, use_tls, sn, timeout=8.0):
    """连接一次。成功返回 (client, connected_event, msg_event, state)，失败返回 (None, 原因)"""
    ok, why = tcp_check(host, port)
    if not ok:
        return None, f"TCP {host}:{port} 不通（{why}）"

    connected = threading.Event()
    got_msg = threading.Event()
    state = {"sn": sn, "connected": False, "reason": None,
             "gcode_state": None, "nozzle": None, "bed": None,
             "home_flag": None, "messages": 0}

    def on_connect(client, userdata, flags, reason_code, properties=None):
        code_val = getattr(reason_code, "value", reason_code)
        state["connected"] = (code_val == 0)
        state["reason"] = str(reason_code)
        if code_val == 0:
            print(f"[连接成功] {host}:{port}  username={USERNAME}")
            topic = f"device/{sn}/report"
            print(f"[订阅] {topic}")
            client.subscribe(topic, qos=0)
        else:
            print(f"[连接被拒] reason={reason_code}")
        connected.set()

    def on_disconnect(client, userdata, *args):
        state["connected"] = False
        print(f"[断线] 已断开 {args}")

    def on_message(client, userdata, msg):
        state["messages"] += 1
        topic = msg.topic
        payload = msg.payload.decode("utf-8", "replace")
        m = SN_RE.match(topic)
        if m and not state["sn"]:
            state["sn"] = m.group(1)
            print(f"[序列号] {state['sn']}")

        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            print(f"[原始] {topic} -> {payload[:200]}")
            return

        if args.dump:
            print(f"[{topic}] {json.dumps(data, ensure_ascii=False)[:4000]}")

        p = data.get("print")
        if isinstance(p, dict):
            if "gcode_state" in p:
                st = p.get("gcode_state")
                if st != state["gcode_state"]:
                    state["gcode_state"] = st
                    print(f"[状态] gcode_state={st}")
            if "nozzle_temper" in p:
                state["nozzle"] = p.get("nozzle_temper")
            if "bed_temper" in p:
                state["bed"] = p.get("bed_temper")
            if "home_flag" in p:
                hf = int(p["home_flag"]) & 0xFFFFFFFF
                if p["home_flag"] != state["home_flag"]:
                    state["home_flag"] = p["home_flag"]
                    print(f"[回零] home_flag={p['home_flag']} (0x{hf:08X}) "
                          f"X={hf & 1} Y={(hf >> 1) & 1} Z={(hf >> 2) & 1}")
            if "command" in p and "result" in p:
                print(f"[回执] print.{p.get('command')} -> {p.get('result')} "
                      f"{p.get('reason', '')}")
        mc = data.get("mc_print")
        if isinstance(mc, dict) and mc.get("command") == "push_info":
            line = (mc.get("param") or "").strip()
            if line:
                print(f"[G-code回显] {line[:300]}")

        if "pushing" in data or "info" in data or "system" in data:
            if not args.dump:
                keys = list(data.keys())
                print(f"[消息] {topic} keys={keys}")

        got_msg.set()

    c = make_client(use_tls=use_tls, code=code)
    c.on_connect = on_connect
    c.on_disconnect = on_disconnect
    c.on_message = on_message

    try:
        c.connect(host, port, keepalive=30)
    except OSError as e:
        return None, f"MQTT connect 失败（{type(e).__name__}: {e}）"

    c.loop_start()

    if not connected.wait(timeout):
        c.loop_stop()
        c.disconnect()
        return None, "等待 CONNACK 超时"

    if not state["connected"]:
        c.loop_stop()
        c.disconnect()
        return None, f"broker 拒绝连接：{state['reason']}"

    return (c, connected, got_msg, state), None


def main():
    global args
    ap = argparse.ArgumentParser(description="Bambu A1 局域网 MQTT 测试")
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--code", default=DEFAULT_CODE)
    ap.add_argument("--sn", default=DEFAULT_SN, help="打印机序列号（A1: 039...）")
    ap.add_argument("--port", type=int, default=0, help="0=自动（先 1883，再 8883/TLS）")
    ap.add_argument("--wait", type=float, default=10.0, help="等待首条状态消息的秒数")
    ap.add_argument("--gcode", default=None, help="测试下发 G-code（如 G28）")
    ap.add_argument("--gwait", type=float, default=8.0, help="G-code 下发后继续等待的秒数")
    ap.add_argument("--force", action="store_true", help="非 IDLE 也强行下发")
    ap.add_argument("--dump", action="store_true", help="打印完整 JSON")
    args = ap.parse_args()

    print(f"目标打印机 {args.host}，访问码 {args.code[:2]}****{args.code[-2:]}")
    print("=" * 60)

    # 依次尝试：用户指定端口 / 1883 明文 / 8883 TLS
    if args.port:
        attempts = [(args.port, args.port == 8883)]
    else:
        attempts = [(1883, False), (8883, True)]

    result = None
    for port, use_tls in attempts:
        print(f"\n>>> 尝试 {'TLS ' if use_tls else '明文'} MQTT {args.host}:{port}")
        res, err = connect_once(args.host, port, args.code, use_tls, args.sn)
        if res:
            result = (port, use_tls, res)
            break
        print(f"    失败：{err}")

    if not result:
        print("\n[结论] 两个端口都连不上。检查：")
        print("  1) 打印机是否已开「局域网模式」（设置 → 第3页）")
        print("  2) 新固件是否还要打开「开发者模式 / Developer Mode」")
        print("  3) 电脑与打印机是否同一网段（ping 一下吧）")
        print("  4) 访问码是否被改过")
        sys.exit(1)

    port, use_tls, (client, connected, got_msg, state) = result
    print(f"\n[OK] 已连接 {args.host}:{port}（{'TLS' if use_tls else '明文'}）")

    # 等打印机主动上报一次，拿到 SN
    if not got_msg.wait(args.wait):
        print(f"[警告] {args.wait:.0f}s 内没有收到 device/# 的消息")
        print("      可能：打印机没在 LAN 模式 / 未开开发者模式 / 网络被隔离")
    time.sleep(0.5)

    if state["sn"]:
        req_topic = f"device/{state['sn']}/request"
        seq = 1

        def send(obj):
            nonlocal seq
            obj["sequence_id"] = str(seq)
            seq += 1
            payload = json.dumps(obj, ensure_ascii=False)
            print(f"[发送] {req_topic} {payload}")
            client.publish(req_topic, payload, qos=0)

        print("\n[拉取] 请求一次全量状态 pushall")
        send({"pushing": {"command": "pushall", "version": 1, "push_target": 1}})
        time.sleep(2.0)

        print(f"[状态] gcode_state={state['gcode_state']} "
              f"nozzle={state['nozzle']} bed={state['bed']} "
              f"home_flag={state['home_flag']}")

        if args.gcode:
            g = args.gcode.replace("\\n", "\n")
            if state["gcode_state"] not in (None, "IDLE") and not args.force:
                print(f"[跳过] gcode_state={state['gcode_state']}，非 IDLE；"
                      f"确认安全可加 --force")
            else:
                print(f"\n[G-code] 下发：{g!r}")
                send({"print": {"command": "gcode_line", "param": g}})
                t0 = time.time()
                while time.time() - t0 < args.gwait:
                    time.sleep(0.5)
                print(f"[状态] 等待 {args.gwait:.0f}s 后 gcode_state={state['gcode_state']} "
                      f"nozzle={state['nozzle']} bed={state['bed']}")

        print("\n[汇总] 收到消息总数 =", state["messages"])
        print("        如 G-code 被拒（result=fail），基本就是没开开发者模式")
    else:
        print("[警告] 没拿到序列号，无法发命令（只完成了连接测试）")

    client.loop_stop()
    client.disconnect()
    print("\n完成，已断开。")


if __name__ == "__main__":
    main()
