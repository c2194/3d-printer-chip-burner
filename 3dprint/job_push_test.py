# -*- coding: utf-8 -*-
"""
job 分段写入测试：向设备推送一个 .job 文件到 SD 卡

用法：
    python job_push_test.py               # 自动等设备上线
    python job_push_test.py <9位设备ID>    # 指定设备

协议：
    {"C":"job-begin","name":"demo","rom":"arm","size":N}
    {"C":"job-chunk","seq":1,"data":"<base64>"}
    {"C":"job-end"}
"""
import base64
import json
import queue
import sys
import time

import paho.mqtt.client as mqtt

HOST = "192.168.1.10"       # 改成运行 broker 的电脑 IP
PORT = 1883
USER = "your_user"          # 与 mqtt_passwd / mqtt_config.json 一致
PASS = "your_password"
UP   = "pgm/s"
CHUNK = 1500          # 每块原始字节数（base64 后约 2000）

q = queue.Queue()
dev_id = sys.argv[1] if len(sys.argv) > 1 else ""
online = []


def on_connect(c, u, flags, rc, props=None):
    print("broker connected:", rc)
    c.subscribe(UP, qos=0)


def on_message(c, u, msg):
    try:
        j = json.loads(msg.payload.decode("utf-8", "ignore"))
    except Exception:
        return
    q.put(j)


def wait_for(cname, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            j = q.get(timeout=0.3)
        except queue.Empty:
            continue
        if str(j.get("C")) == cname:
            return j
    return None


def main():
    global dev_id

    cli = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="jobtest")
    if USER:
        cli.username_pw_set(USER, PASS)
    cli.on_connect = on_connect
    cli.on_message = on_message
    cli.connect(HOST, PORT, 30)
    cli.loop_start()

    # 等设备上线消息，拿到 ID
    if not dev_id:
        print("等待设备上线（最多 8 秒）…")
        j = wait_for("HI", 8.0)
        if j:
            dev_id = str(j.get("ID") or "")
    if not dev_id:
        print("!! 没拿到设备 ID，请确认设备已连上 broker，或用参数指定")
        cli.loop_stop()
        return

    down = "pgm/c/" + dev_id
    print("设备 ID:", dev_id)

    # 构造一个示例 job
    job = {
        "name": "testjob",
        "printer": {"type": "a1", "host": "192.168.1.100", "code": "YOUR_ACCESS_CODE",
                    "user": "bblp", "sn": "YOUR_PRINTER_SN"},
        "firmware": {"rom": "arm", "name": "demo.bin", "list_id": 1},
        "motion": {
            "home": "G28",
            "start":  {"x": 20, "y": 20, "z": 120},
            "zero":   {"x": 20, "y": 20, "z": 120},
            "corner": {"x": 200, "y": 180, "z": 120},
            "press": 1.8,
            "lift": 20,
        },
        "path": [{"x": 20 + i * 30, "y": 20 + j * 30}
                 for j in range(4) for i in range(4)],
    }
    data = json.dumps(job, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    print("job 大小:", len(data), "字节")

    # ① begin
    cli.publish(down, json.dumps({
        "C": "job-begin", "name": job["name"],
        "rom": job["firmware"]["rom"], "size": len(data),
    }))
    r = wait_for("job-begin")
    if not r or str(r.get("ok")) != "1":
        print("!! begin 失败:", r)
        cli.loop_stop()
        return
    print("begin ok:", r.get("path"))

    # ② chunks
    seq = 0
    off = 0
    while off < len(data):
        piece = data[off:off + CHUNK]
        off += len(piece)
        seq += 1
        b64 = base64.b64encode(piece).decode("ascii")
        cli.publish(down, json.dumps({"C": "job-chunk", "seq": seq, "data": b64}))
        r = wait_for("job-chunk")
        if not r or str(r.get("ok")) != "1":
            print("!! chunk %d 失败:" % seq, r)
            cli.loop_stop()
            return
        print("  chunk %d/%d  got=%s" % (seq, (len(data) + CHUNK - 1) // CHUNK, r.get("got")))

    # ③ end
    cli.publish(down, json.dumps({"C": "job-end"}))
    r = wait_for("job-end")
    if not r or str(r.get("ok")) != "1":
        print("!! end 失败:", r)
    else:
        print("完成:", r.get("path"), r.get("size"), "字节")

    cli.loop_stop()
    cli.disconnect()


if __name__ == "__main__":
    main()
