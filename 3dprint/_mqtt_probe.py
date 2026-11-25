import json, os, sys, time
import paho.mqtt.client as mqtt

# 用法：_mqtt_probe.py <设备ID> 命令[:listID] ...
# 环境变量 PROBE_WAIT=最长等待秒数（默认 6）；PROBE_UNTIL=1 时收到 esp-write 的 done/fail 即退出
cmds = [({"C": a.split(":")[0], "listID": a.split(":")[1]} if ":" in a else {"C": a}) for a in sys.argv[2:]] or [{"C": "getV"}]
dev = sys.argv[1]
wait = float(os.environ.get("PROBE_WAIT", "6"))
until = os.environ.get("PROBE_UNTIL") == "1"
t0 = time.time()
finished = False


def on_connect(c, u, f, rc, props=None):
    c.subscribe("pgm/s")
    for cmd in cmds:
        c.publish(f"pgm/c/{dev}", json.dumps(cmd))
        time.sleep(0.5)


def on_message(c, u, m):
    global finished
    txt = m.payload.decode("utf-8", "replace")
    print("[%5.1fs] %s" % (time.time() - t0, txt[:300]), flush=True)
    try:
        j = json.loads(txt)
    except Exception:
        return
    if until and j.get("C") == "esp-write" and j.get("st") in ("done", "fail"):
        finished = True


c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="probe1")
c.username_pw_set("your_user", "your_password")   # 与 mqtt_passwd 一致
c.on_connect = on_connect
c.on_message = on_message
c.connect("127.0.0.1", 1883)
c.loop_start()
while time.time() - t0 < wait and not finished:
    time.sleep(0.2)
time.sleep(0.5)
c.loop_stop()
