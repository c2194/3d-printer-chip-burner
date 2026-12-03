# -*- coding: utf-8 -*-
"""
A1 路径规划 Web 服务（Flask）

用途：在网页上规划 3D 打印机 X/Y 行走路径，为自动芯片烧录做点位规划。

运行：
    pip install flask
    python planner_app.py
然后浏览器打开 http://127.0.0.1:5000

当前进度：
    [x] 顶部菜单 + 中间操作区 布局
    [x] “创建目标板”按钮 -> 弹窗输入 横向/纵向 数量 -> 确定/取消
    [x] 目标板矩阵绘制 / 板间距录入
    [x] 打印机 MQTT（A1）
    [x] 设备 MQTT（paho-mqtt，pgm/s / pgm/c/<ID>）
    [ ] 点位编辑 / 路径生成
"""
from flask import Flask, Response, jsonify, request, send_from_directory

import base64
import json
import os
import re
import ssl
import threading
import time
from collections import deque

import paho.mqtt.client as mqtt

app = Flask(__name__)

HOST = "127.0.0.1"
PORT = 5000

# 目标板尺寸限制（防止手滑输入过大）
MIN_COUNT = 1
MAX_COUNT = 50

# 每个小板上的烧录触点数量
CONTACTS_PER_BOARD = 4

# 高度 / 压紧高度允许的上限（mm）
MAX_HEIGHT = 1000.0

# ---------------- 打印机 MQTT ----------------
BAMBU_HOST = "192.168.1.100"
BAMBU_PORT = 8883
BAMBU_CODE = ""
BAMBU_SN   = ""


class BambuLink:
    """A1 局域网 MQTT：8883 + TLS（自签）+ 用户名 bblp + 访问码"""

    def __init__(self, host, port, code, sn):
        self.host = host
        self.port = port
        self.code = code
        self.sn = sn
        self._lock = threading.Lock()
        self._cli = None
        self._ready = threading.Event()
        self._seq = 0
        self.state = {}
        self.last_error = ""

    # ---- 回调 ----
    def _on_connect(self, client, userdata, flags, rc, props=None):
        failed = getattr(rc, "is_failure", None)
        if failed is None:
            failed = (rc != 0)
        if failed:
            self.last_error = "connect rc=%s" % (rc,)
            self._ready.clear()
            return
        # 必须精确订阅，通配符会被 broker 踢下
        client.subscribe("device/%s/report" % self.sn, qos=0)
        # push_status 是增量推送，连上后先要一份全量快照
        client.publish("device/%s/request" % self.sn, json.dumps({
            "pushing": {"sequence_id": "0", "command": "pushall",
                        "version": 1, "push_target": 1}
        }), qos=0)
        self.last_error = ""
        self._ready.set()

    def _on_disconnect(self, client, userdata, flags, rc, props=None):
        self._ready.clear()

    def _on_message(self, client, userdata, msg):
        try:
            payload = json.loads(msg.payload.decode("utf-8", "ignore"))
        except Exception:
            return
        p = payload.get("print")
        if isinstance(p, dict):
            self.state.update(p)

    # ---- 连接 ----
    def ensure(self, timeout=5.0):
        if self._ready.is_set():
            return True
        with self._lock:
            if self._ready.is_set():
                return True
            try:
                if self._cli is not None:
                    try:
                        self._cli.loop_stop()
                        self._cli.disconnect()
                    except Exception:
                        pass
                    self._cli = None

                cli = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id="bambu_planner")
                cli.username_pw_set("bblp", self.code)
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                cli.tls_set_context(ctx)
                cli.on_connect = self._on_connect
                cli.on_disconnect = self._on_disconnect
                cli.on_message = self._on_message
                cli.connect(self.host, self.port, 20)
                cli.loop_start()
                self._cli = cli

                if not self._ready.wait(timeout):
                    self.last_error = self.last_error or "连接超时"
                    return False
                return True
            except Exception as e:
                self.last_error = str(e)
                return False

    def close(self):
        """断开并释放（重新配置打印机时调用）"""
        with self._lock:
            cli, self._cli = self._cli, None
            self._ready.clear()
        if cli is not None:
            try:
                cli.loop_stop()
            except Exception:
                pass
            try:
                cli.disconnect()
            except Exception:
                pass

    # ---- 发送 ----
    def send_gcode(self, gcode):
        if not self.ensure():
            return False
        self._seq += 1
        payload = {"print": {
            "sequence_id": str(self._seq),
            "command": "gcode_line",
            "param": gcode,
        }}
        try:
            info = self._cli.publish("device/%s/request" % self.sn,
                                     json.dumps(payload), qos=0)
            if info.rc != 0:
                self.last_error = "publish rc=%s" % (info.rc,)
                return False
            return True
        except Exception as e:
            self.last_error = str(e)
            return False

    # ---- 状态 ----
    def snapshot(self):
        st = dict(self.state)
        try:
            hf = int(st.get("home_flag", 0) or 0)
        except (TypeError, ValueError):
            hf = 0
        return {
            "connected": self._ready.is_set(),
            "home_flag": hf,
            "homing": [bool(hf & 1), bool(hf & 2), bool(hf & 4)],
            "gcode_state": st.get("gcode_state"),
            "nozzle_temper": st.get("nozzle_temper"),
            "bed_temper": st.get("bed_temper"),
            "error": self.last_error,
        }


# ---------------- 打印机配置（持久化） ----------------
PRINTER_CFG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "printer_config.json")

DEFAULT_PRINTER_CFG = {
    "type": "a1",
    "host": BAMBU_HOST,
    "code": BAMBU_CODE,
    "sn":   BAMBU_SN,
}


def load_printer_cfg():
    try:
        with open(PRINTER_CFG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        for k, v in DEFAULT_PRINTER_CFG.items():
            cfg.setdefault(k, v)
        return cfg
    except Exception:
        return dict(DEFAULT_PRINTER_CFG)


def save_printer_cfg(cfg):
    try:
        with open(PRINTER_CFG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        print("[PRINTER] 保存配置失败:", e)
        return False


printer_cfg = load_printer_cfg()
bambu = BambuLink(printer_cfg["host"], BAMBU_PORT,
                  printer_cfg["code"], printer_cfg["sn"])


# ---------------- 设备 MQTT（ESP32 烧录器） ----------------
DEV_TOPIC_UP = "pgm/s"              # 设备 -> PC（所有设备共用）
DEV_TOPIC_DOWN = "pgm/c/%s"         # PC -> 设备：pgm/c/<9位ID>

MQTT_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "mqtt_config.json")
MQTT_DEFAULT = {
    "host": "",
    "port": 1883,
    "username": "",
    "password": "",
    "tls": False,
    "tls_insecure": True,
}


def load_mqtt_config():
    cfg = dict(MQTT_DEFAULT)
    try:
        with open(MQTT_CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for key in MQTT_DEFAULT:
                if key in data:
                    cfg[key] = data[key]
    except FileNotFoundError:
        pass
    except Exception as e:
        print("[MQTT] 配置读取失败:", e)
    return cfg


def save_mqtt_config(cfg):
    try:
        tmp = MQTT_CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, MQTT_CONFIG_PATH)
    except Exception as e:
        print("[MQTT] 配置保存失败:", e)


def _mqtt_log(text):
    print("%s [MQTT] %s" % (time.strftime("%H:%M:%S"), text), flush=True)


DEV_BCAST_ID = "all"                 # 广播主题 pgm/c/all（新固件收到 hello 立即回 HI）
KNOWN_DEV_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "mqtt_devices.json")


def _load_known_devices():
    try:
        with open(KNOWN_DEV_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [str(x) for x in data if x]
    except FileNotFoundError:
        pass
    except Exception as e:
        print("[MQTT] 已知设备读取失败:", e)
    return []


def _save_known_devices(ids):
    try:
        tmp = KNOWN_DEV_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(list(ids), f, ensure_ascii=False)
        os.replace(tmp, KNOWN_DEV_PATH)
    except Exception as e:
        print("[MQTT] 已知设备保存失败:", e)


def _mqtt_match(expect, data):
    """判断上行消息是否为某个请求的响应（设备协议没有请求号）。"""
    if str(data.get("C") or "") != expect:
        return False
    if expect == "getV":
        return "re" in data
    if expect in ("esp-list", "arm-list"):
        return "list" in data
    if expect == "esp-info":
        return ("ok" in data) or ("err" in data)
    if expect in ("esp-write", "arm-write"):
        return data.get("st") in ("done", "fail")
    return True


class DeviceLink:
    """ESP32 烧录器 MQTT 客户端。

    - 订阅 pgm/s（所有设备共用上行）
    - 发布 pgm/c/<9位ID>（ID 来自设备上线消息 HI）
    - 设备响应没有 ID/请求号，因此 request() 串行化，避免多设备串台
    """

    ONLINE_WINDOW = 300.0   # 5 分钟内有消息算“在线”（设备只在 HI/响应时上报）

    def __init__(self, cfg):
        self._lock = threading.RLock()
        self._req_lock = threading.Lock()
        self._waiters = []
        self._cli = None
        self._cfg = dict(cfg)
        self._client_id = "planner-%d" % os.getpid()
        self.connected = False
        self.connecting = False
        self.last_error = ""
        self.devices = {}
        self.known = _load_known_devices()   # 历史上见过的设备 ID（重启后靠它主动探测）
        self.events = deque(maxlen=200)
        self.progress = None          # 最近一条烧录进度 {ts, pct, firmware, c}

    # ---- 配置 ----
    def configure(self, data):
        _mqtt_log("配置更新 host=%s port=%s user=%s tls=%s" % (
            data.get("host"), data.get("port"), data.get("username") or "-",
            bool(data.get("tls"))))
        with self._lock:
            if "host" in data:
                self._cfg["host"] = str(data["host"]).strip()
            if "port" in data:
                self._cfg["port"] = int(data["port"])
            if "username" in data:
                self._cfg["username"] = str(data["username"]).strip()
            if "password" in data and data["password"] != "":
                self._cfg["password"] = str(data["password"])
            if "tls" in data:
                self._cfg["tls"] = bool(data["tls"])
            if "tls_insecure" in data:
                self._cfg["tls_insecure"] = bool(data["tls_insecure"])
            save_mqtt_config(self._cfg)
            cfg = dict(self._cfg)
        self.restart()
        return cfg

    # ---- 连接 ----
    def start(self):
        with self._lock:
            if self._cli is not None:
                return True
            cfg = dict(self._cfg)

        host = str(cfg.get("host") or "").strip()
        if not host:
            with self._lock:
                self.last_error = "未配置服务器地址"
            return False
        try:
            port = int(cfg.get("port") or 1883)
        except (TypeError, ValueError):
            port = 1883

        cli = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                          client_id=self._client_id,
                          clean_session=True)
        username = str(cfg.get("username") or "")
        if username:
            cli.username_pw_set(username, str(cfg.get("password") or ""))
        if cfg.get("tls"):
            ctx = ssl.create_default_context()
            if cfg.get("tls_insecure", True):
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            cli.tls_set_context(ctx)
        cli.reconnect_delay_set(min_delay=1, max_delay=30)
        cli.on_connect = self._on_connect
        cli.on_connect_fail = self._on_connect_fail
        cli.on_disconnect = self._on_disconnect
        cli.on_message = self._on_message

        with self._lock:
            self._cli = cli
            self.connecting = True
            self.last_error = ""
        _mqtt_log("连接 %s:%s%s …" % (host, port, " (TLS)" if cfg.get("tls") else ""))
        try:
            cli.connect_async(host, port, keepalive=30)
            cli.loop_start()
        except Exception as e:
            with self._lock:
                self._cli = None
                self.connecting = False
                self.last_error = "启动失败: %s" % (e,)
            return False
        return True

    def stop(self):
        with self._lock:
            cli, self._cli = self._cli, None
            self.connected = False
            self.connecting = False
        if cli is None:
            return
        try:
            cli.disconnect()
        except Exception:
            pass
        try:
            cli.loop_stop()
        except Exception:
            pass

    def restart(self):
        self.stop()
        return self.start()

    # ---- 回调 ----
    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        failed = getattr(reason_code, "is_failure", None)
        if failed is None:
            failed = (reason_code != 0)
        if failed:
            with self._lock:
                self.connected = False
                self.connecting = False
                self.last_error = "连接被拒绝: %s" % (reason_code,)
            _mqtt_log("连接被拒绝: %s" % (reason_code,))
            return
        client.subscribe(DEV_TOPIC_UP, qos=0)
        with self._lock:
            self.connected = True
            self.connecting = False
            self.last_error = ""
            host = self._cfg.get("host")
            port = self._cfg.get("port")
        _mqtt_log("已连接 broker %s:%s，订阅 %s" % (host, port, DEV_TOPIC_UP))
        # 连上就主动找设备（不等设备心跳）；放后台线程，别阻塞 paho 网络线程
        threading.Thread(target=self.discover, daemon=True).start()

    def _on_connect_fail(self, client, userdata):
        with self._lock:
            self.connected = False
            self.connecting = False
            self.last_error = "连接失败：服务器不可达"
            host = self._cfg.get("host")
            port = self._cfg.get("port")
        _mqtt_log("连接失败：%s:%s 不可达（稍后自动重试）" % (host, port))

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        rc = getattr(reason_code, "value", reason_code)
        with self._lock:
            was_running = self._cli is not None
            self.connected = False
            self.connecting = False
            if was_running and rc != 0:
                self.last_error = "连接断开: %s" % (reason_code,)
        if was_running:
            _mqtt_log("broker 连接断开 rc=%s（稍后自动重试）" % (reason_code,))

    def _on_message(self, client, userdata, msg):
        try:
            text = msg.payload.decode("utf-8", "ignore").strip()
            data = json.loads(text)
        except Exception:
            return
        if not isinstance(data, dict):
            return

        cmd = str(data.get("C") or data.get("c") or "")
        dev_id = str(data.get("ID") or data.get("id") or "")
        now = time.time()

        _mqtt_log("<- %s %s" % (DEV_TOPIC_UP, text))
        if cmd == "HI":
            _mqtt_log("设备上线 ID=%s" % (dev_id or "?"))

        new_known = False
        with self._lock:
            if dev_id:
                dev = self.devices.get(dev_id)
                if dev is None:
                    dev = {"id": dev_id, "first_seen": now}
                    self.devices[dev_id] = dev
                dev["last_seen"] = now
                dev["last"] = data
                if dev_id not in self.known:
                    self.known.append(dev_id)
                    new_known = True
            self.events.appendleft({
                "ts": now,
                "c": cmd,
                "id": dev_id,
                "text": text[:600],
            })
            waiters = list(self._waiters)

        if new_known:
            _save_known_devices(self.known)

        for waiter in waiters:
            if waiter["expect"] == cmd and _mqtt_match(cmd, data):
                waiter["response"] = data
                waiter["event"].set()
                break
            if waiter["expect"] == cmd and data.get("st") == "burn":
                waiter["activity"] = now          # 有进度 = 仍在烧录，续期空闲超时

        if cmd.endswith("-write") and data.get("st") == "burn":
            try:
                pct = int(str(data.get("pct") or "0"))
            except ValueError:
                pct = 0
            self.progress = {"ts": now, "c": cmd, "pct": pct,
                             "firmware": str(data.get("firmware") or "")}

    # ---- 发送 ----
    def publish(self, dev_id, cmd):
        if not self.start():
            return False, self.last_error or "MQTT 未启动"
        # 刚保存配置就点命令时，给 TCP/TLS 握手一点时间
        deadline = time.time() + 2.0
        while not self.connected and time.time() < deadline:
            time.sleep(0.05)
        with self._lock:
            cli = self._cli
            connected = self.connected
        if cli is None:
            return False, "MQTT 客户端未创建"
        if not connected:
            return False, self.last_error or "MQTT 未连接"
        payload = json.dumps(cmd, ensure_ascii=False, separators=(",", ":"))
        _mqtt_log("-> %s %s" % (DEV_TOPIC_DOWN % dev_id, payload))
        try:
            info = cli.publish(DEV_TOPIC_DOWN % dev_id, payload, qos=0)
            if info.rc != 0:
                return False, "publish rc=%s" % (info.rc,)
            return True, None
        except Exception as e:
            return False, str(e)

    def request(self, dev_id, cmd, expect=None, timeout=5.0):
        expect = expect or str(cmd.get("C") or "")
        if not expect:
            return None, "命令缺少 C 字段"
        if not self.start():
            return None, self.last_error or "MQTT 未启动"

        # 设备响应没有 ID/请求号，并发请求会串台 → 串行等待
        with self._req_lock:
            if not self.connected:
                deadline = time.time() + min(3.0, timeout)
                while not self.connected and time.time() < deadline:
                    time.sleep(0.05)
            if not self.connected:
                return None, self.last_error or "MQTT 未连接"

            waiter = {
                "expect": expect,
                "event": threading.Event(),
                "response": None,
                "activity": time.time(),
            }
            if expect.endswith("-write"):
                self.progress = None
            with self._lock:
                self._waiters.append(waiter)
            try:
                ok, err = self.publish(dev_id, cmd)
                if not ok:
                    return None, err
                # timeout 为"空闲超时"：收到烧录进度（st=burn）就续期；总时长另设上限
                hard_end = time.time() + 900.0
                got = False
                while True:
                    now = time.time()
                    remain = min(waiter["activity"] + timeout, hard_end) - now
                    if remain <= 0:
                        break
                    if waiter["event"].wait(min(remain, 0.5)):
                        got = True
                        break
                if not got:
                    _mqtt_log("等待 %s 响应超时（%ss）" % (expect, timeout))
                    return None, "等待响应超时"
                resp = waiter["response"]
                with self._lock:
                    dev = self.devices.get(dev_id)
                    if dev is None:
                        dev = {"id": dev_id, "first_seen": time.time()}
                        self.devices[dev_id] = dev
                    dev["last_seen"] = time.time()
                    if isinstance(resp, dict):
                        dev["last"] = resp
                        if expect == "getV" and resp.get("re"):
                            dev["ver"] = str(resp["re"])
                return resp, None
            finally:
                with self._lock:
                    if waiter in self._waiters:
                        self._waiters.remove(waiter)

    # ---- 发现 ----
    def discover(self, probe_timeout=1.5):
        """主动找设备：广播 hello（新固件立即回 HI）+ 对久未出声的已知设备发 getV 验证。

        设备只在连接成功 / 每 20 秒心跳时发 HI；电脑端后启动或重启时
        不能干等心跳，所以这里主动问。验证失败的设备记为离线。
        """
        if not self.start():
            return
        deadline = time.time() + 2.0
        while not self.connected and time.time() < deadline:
            time.sleep(0.05)
        if not self.connected:
            return
        self.publish(DEV_BCAST_ID, {"C": "hello"})
        time.sleep(0.6)                       # 给新固件的 HI 一点时间

        with self._lock:
            ids = list(dict.fromkeys(list(self.known) + list(self.devices.keys())))
        for dev_id in ids:
            with self._lock:
                dev = self.devices.get(dev_id)
                fresh = dev is not None and (time.time() - dev.get("last_seen", 0)) < 15.0
            if fresh:
                continue
            resp, _err = self.request(dev_id, {"C": "getV"},
                                      expect="getV", timeout=probe_timeout)
            if resp is None:
                with self._lock:
                    d = self.devices.get(dev_id)
                    if d is not None:
                        d["last_seen"] = 0.0   # 探测无应答 → 离线

    # ---- 状态 ----
    def status(self):
        now = time.time()
        with self._lock:
            devices = []
            for dev in self.devices.values():
                age = max(0.0, now - dev.get("last_seen", now))
                devices.append({
                    "id": dev["id"],
                    "ver": dev.get("ver", ""),
                    "online": age < self.ONLINE_WINDOW,
                    "age": round(age, 1),
                    "last": dev.get("last", {}),
                })
            devices.sort(key=lambda d: d["id"])
            cfg = dict(self._cfg)
            return {
                "configured": bool(str(cfg.get("host") or "").strip()),
                "connected": self.connected,
                "connecting": self.connecting,
                "host": cfg.get("host") or "",
                "port": cfg.get("port") or 1883,
                "username": cfg.get("username") or "",
                "has_password": bool(cfg.get("password")),
                "tls": bool(cfg.get("tls")),
                "tls_insecure": bool(cfg.get("tls_insecure", True)),
                "client_id": self._client_id,
                "error": self.last_error,
                "devices": devices,
                "events": list(self.events)[:80],
                "now": now,
            }


devlink = DeviceLink(load_mqtt_config())

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>A1 路径规划</title>
<style>
  :root{
    --green:#22c55e;
    --green-d:#16a34a;
    --bg:#f5f7fa;
    --panel:#ffffff;
    --line:#e2e8f0;
    --text:#1e293b;
    --muted:#8b98a9;
  }
  *{box-sizing:border-box;}
  html,body{height:100%;margin:0;}
  body{
    font-family:"Segoe UI","Microsoft YaHei",system-ui,sans-serif;
    background:var(--bg);color:var(--text);
    display:flex;flex-direction:column;
  }

  /* ---------- 四步流程 ---------- */
  .flow{
    flex:0 0 auto;
    display:flex;align-items:center;justify-content:center;gap:14px;
    padding:18px 20px;
    background:var(--panel);
    border-bottom:1px solid var(--line);
    box-shadow:0 1px 3px rgba(15,23,42,.04);
  }
  .flow .arrow{font-size:22px;color:#cbd5e1;user-select:none;}
  .flow .step{
    position:relative;
    width:148px;height:116px;padding:12px 8px;
    display:flex;flex-direction:column;align-items:center;justify-content:center;gap:5px;
    font-family:inherit;color:#475569;
    background:#fff;border:2px solid var(--line);border-radius:20px;
    cursor:pointer;transition:.15s;
  }
  .flow .step:hover:not(:disabled){
    transform:translateY(-2px);box-shadow:0 6px 16px rgba(15,23,42,.08);
  }
  .flow .step .no{
    position:absolute;top:8px;left:12px;
    width:20px;height:20px;line-height:20px;text-align:center;
    font-size:11px;font-weight:700;color:#fff;background:#cbd5e1;border-radius:50%;
  }
  .flow .step .ico{font-size:28px;line-height:1;}
  .flow .step .ttl{font-size:14px;font-weight:600;color:var(--text);}
  .flow .step .sub{font-size:12px;color:var(--muted);}
  .flow .step.active{border-color:var(--green);background:#f0fdf4;}
  .flow .step.active .no{background:var(--green);}
  .flow .step.done{border-color:#bbf7d0;background:#f7fef9;}
  .flow .step.done .no{background:var(--green-d);}
  .flow .step.done .sub{color:var(--green-d);}
  .flow .step:disabled{cursor:not-allowed;opacity:.5;background:#f8fafc;}
  .mqtt-link{
    position:fixed;right:14px;bottom:12px;z-index:5;
    height:28px;padding:0 12px;font-size:12px;font-family:inherit;
    color:#64748b;background:#fff;border:1px solid var(--line);border-radius:14px;
    cursor:pointer;
  }
  .mqtt-link:hover{color:var(--text);background:#f1f5f9;}

  /* ---------- 中间操作区 ---------- */
  .stage{
    flex:1 1 auto;min-height:0;position:relative;overflow:auto;
    display:flex;
    padding:28px;
  }
  .placeholder{
    width:100%;max-width:760px;
    min-height:340px;
    margin:auto;              /* 居中；内容超出时自动归零，可从顶部开始滚动 */
    display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;
    border:2px dashed #cbd5e1;border-radius:14px;
    background:var(--panel);
    color:var(--muted);font-size:14px;
    transition:.2s;
  }
  .placeholder.filled{
    border-style:solid;border-color:#bbf7d0;background:#f7fef9;color:var(--text);
    align-items:stretch;justify-content:flex-start;padding:22px;
  }
  .placeholder .big{font-size:32px;line-height:1;}
  .placeholder .hint{font-size:12.5px;color:var(--muted);}

  .board-head{
    display:flex;align-items:center;gap:14px;flex-wrap:wrap;
    padding-bottom:14px;margin-bottom:14px;border-bottom:1px solid #dcfce7;
  }
  .board-head .title{font-size:15px;font-weight:600;}
  .board-head .meta{font-size:13px;color:#64748b;}
  .board-head .meta b{color:var(--green-d);font-weight:600;}
  .board-edit{
    height:26px;padding:0 12px;
    font-size:12.5px;font-family:inherit;color:var(--green-d);
    background:#fff;border:1px solid var(--green);border-radius:6px;
    cursor:pointer;transition:.15s;white-space:nowrap;
  }
  .board-edit:hover{background:#f0fdf4;}
  /* 信息条上的行内小输入框 */
  .mini{
    display:inline-flex;align-items:center;gap:5px;
    font-size:12.5px;color:#64748b;white-space:nowrap;
  }
  .mini input{
    width:62px;height:28px;padding:0 8px;
    font-size:13px;font-family:inherit;color:var(--text);
    background:#fff;border:1px solid var(--line);border-radius:6px;
    outline:none;transition:.15s;
  }
  .mini input:focus{
    border-color:var(--green);box-shadow:0 0 0 3px rgba(34,197,94,.15);
  }
  .board-align{
    height:30px;padding:0 16px;margin-left:auto;
    font-size:13px;font-weight:600;font-family:inherit;
    color:#fff;background:var(--green);border:0;border-radius:8px;
    cursor:pointer;transition:.15s;white-space:nowrap;
  }
  .board-align:hover{background:var(--green-d);}
  .board-align[hidden]{display:none;}
  .align-acts{display:flex;gap:8px;margin-left:auto;flex-wrap:wrap;}
  .align-acts .board-align{margin-left:0;}
  .board-align:disabled{background:#e2e8f0;color:#94a3b8;cursor:not-allowed;}
  .board-align:disabled:hover{background:#e2e8f0;}
  .board-align.done{background:#dcfce7;color:var(--green-d);border:1px solid #86efac;}
  .board-align.done:hover{background:#bbf7d0;}

  /* ---------- 画布 / 目标板矩阵 ---------- */
  .board-canvas{
    flex:1 1 auto;min-height:260px;
    padding:18px;
    border:1px solid var(--line);border-radius:10px;
    background:
      repeating-linear-gradient(0deg,rgba(241,245,249,.75) 0 1px,transparent 1px 24px),
      repeating-linear-gradient(90deg,rgba(241,245,249,.75) 0 1px,transparent 1px 24px);
    background-color:#fff;
    overflow:auto;
  }
  .canvas-tip{
    display:flex;align-items:center;gap:18px;flex-wrap:wrap;
    margin-bottom:14px;font-size:12.5px;color:#7c8a9c;
  }
  .canvas-tip .legend{display:inline-flex;align-items:center;gap:6px;}
  .canvas-tip .legend i{
    width:6px;height:6px;border-radius:50%;
    background:radial-gradient(circle at 34% 30%,#fde68a 0%,#f59e0b 45%,#b45309 100%);
  }

  .board-grid{
    display:grid;
    gap:0;
    justify-content:center;
    align-content:start;
    /* 外层只画上/左边线，格子各自画右/下边线 -> 全图单线无缝 */
    border-top:1px solid #dbe3ec;
    border-left:1px solid #dbe3ec;
  }
  .board-cell{
    position:relative;
    min-height:96px;
    display:flex;
    flex-direction:column;
    align-items:flex-start;
    justify-content:flex-start;
    gap:7px;
    padding:9px 0 10px 11px;
    background:#fff;
    border-right:1px solid #dbe3ec;
    border-bottom:1px solid #dbe3ec;
    border-radius:0;
    transition:background .15s,box-shadow .15s;
    cursor:default;
  }
  .board-cell:hover{
    background:#f6fef9;
    box-shadow:inset 0 0 0 2px #86efac;
  }
  .cell-idx{
    font-size:11px;font-weight:600;letter-spacing:.3px;line-height:1;
    color:#a3b0c0;
  }
  /* 4 个模拟烧录触点（横向排列） */
  .contacts{
    display:flex;flex-direction:row;align-items:center;
    gap:4px;
  }
  .contact{
    width:6px;height:6px;border-radius:50%;
    background:radial-gradient(circle at 34% 30%,#fde68a 0%,#f59e0b 50%,#b45309 100%);
  }

  /* ---------- 板间距标注 ---------- */
  .board-wrap{
    position:relative;
    /* 跟随板阵真实宽度：大阵列时整体变宽，让画布滚动而不是把 SVG 裁掉 */
    width:max-content;
    min-width:100%;
  }
  .overlay{
    position:absolute;inset:0;width:100%;height:100%;
    pointer-events:none;overflow:visible;
  }
  .tags{position:absolute;inset:0;pointer-events:none;}

  .spacer{
    fill:none;
    stroke:#ef4444;stroke-width:1.5;
    stroke-linecap:round;stroke-linejoin:round;
    stroke-dasharray:5 4;
    animation:spacerBlink 1.1s ease-in-out infinite;
  }
  /* 已录入间距：停止闪烁 */
  .spacer.done{
    animation:none;
    opacity:1;
    stroke:#f87171;
  }
  @keyframes spacerBlink{
    0%,100%{opacity:1}
    50%{opacity:.18}
  }
  /* 隐形加粗热区，方便点中细线 */
  .spacer-hot{
    fill:none;stroke:transparent;stroke-width:14;
    pointer-events:stroke;cursor:pointer;
  }

  .spacer-tag{
    position:absolute;
    padding:1px 7px;
    font-size:11px;line-height:16px;white-space:nowrap;
    color:#dc2626;background:#fff;
    border:1px solid #fecaca;border-radius:5px;
    box-shadow:0 1px 3px rgba(239,68,68,.15);
    cursor:pointer;pointer-events:auto;
    transition:.15s;
  }
  .spacer-tag:hover{background:#fef2f2;border-color:#ef4444;}
  .spacer-tag .ph{color:#f87171;}
  .spacer-tag .val{font-weight:700;}

  /* ---------- 弹窗 ---------- */
  .mask{
    position:fixed;inset:0;z-index:100;
    display:none;align-items:center;justify-content:center;
    background:rgba(15,23,42,.45);
    backdrop-filter:blur(2px);
  }
  .mask.show{display:flex;}
  .modal{
    width:360px;background:var(--panel);border-radius:14px;
    box-shadow:0 20px 50px rgba(15,23,42,.25);
    max-height:calc(100vh - 40px);
    overflow-x:hidden;overflow-y:auto;   /* 内容超出浏览器高度时弹窗内出现滚动条 */
    animation:pop .16s ease-out;
  }
  @keyframes pop{from{transform:scale(.96);opacity:0}to{transform:scale(1);opacity:1}}
  .modal-title{
    padding:18px 22px 4px;font-size:15px;font-weight:600;
  }
  .modal-body{padding:14px 22px 6px;}
  .field{
    display:flex;align-items:center;gap:12px;margin-bottom:14px;
  }
  .field label{
    flex:0 0 64px;text-align:right;
    font-size:13.5px;color:#475569;
  }
  .field input{
    flex:1 1 auto;height:36px;padding:0 12px;
    font-size:14px;font-family:inherit;color:var(--text);
    background:#fff;border:1px solid var(--line);border-radius:8px;
    outline:none;transition:.15s;
  }
  .field input:focus{
    border-color:var(--green);box-shadow:0 0 0 3px rgba(34,197,94,.15);
  }
  .field .unit{flex:0 0 auto;font-size:12.5px;color:var(--muted);}
  .modal-foot{
    display:flex;justify-content:flex-end;gap:10px;
    padding:8px 22px 18px;
  }
  .btn{
    height:34px;padding:0 18px;
    font-size:13.5px;font-family:inherit;
    border-radius:8px;border:1px solid transparent;
    cursor:pointer;transition:.15s;
  }
  .btn.primary{
    color:#fff;background:var(--green);
  }
  .btn.primary:hover{background:var(--green-d);}
  .btn.ghost{
    color:#475569;background:#fff;border-color:var(--line);
  }
  .btn.ghost:hover{background:#f8fafc;}
  .btn.ghost.sel,.btn.ghost.sel:hover{
    color:#fff;background:var(--green);border-color:var(--green);
  }
  .err{
    min-height:18px;font-size:12.5px;color:#dc2626;
    padding:0 22px 4px;
  }

  /* ---------- 对接触点弹窗 ---------- */
  .btn.block{
    display:block;width:100%;height:40px;font-size:14px;
  }
  .align-hint{
    display:flex;align-items:center;gap:10px;
    padding:6px 2px 16px;
    font-size:13.5px;color:#475569;line-height:1.5;
  }

  /* 步骤提示：累加显示，不覆盖 */
  .align-steps{
    display:flex;flex-direction:column;gap:10px;
    padding:6px 2px 16px;
  }
  .align-step{
    display:flex;align-items:flex-start;gap:10px;
    font-size:13.5px;color:#475569;line-height:1.5;
  }
  .align-step .dot{
    flex:0 0 auto;box-sizing:border-box;
    width:16px;height:16px;border-radius:50%;margin-top:1px;
    border:2px solid #bbf7d0;border-top-color:var(--green);
    animation:spin .8s linear infinite;
  }
  .align-step.done .dot{
    animation:none;border-color:var(--green);background:var(--green);
  }
  .align-step.done{color:#94a3b8;}

  /* 步骤 3：安装提示与设备列表 */
  .mount-tips{
    font-size:13.5px;color:#475569;line-height:1.8;
    padding:2px 2px 16px;
  }
  .mount-tips p{margin:0;}
  .job-info{
    margin-top:10px;padding:8px 10px;border-radius:8px;
    font-size:12.5px;line-height:1.7;
    background:#f0fdf4;color:#166534;border:1px solid #bbf7d0;
  }
  .job-info.none{background:#f8fafc;color:#64748b;border-color:var(--line);}
  .dev-list{
    margin-top:14px;
    border:1px solid var(--line);border-radius:8px;
    background:#fcfdfe;padding:6px 10px;
    max-height:160px;overflow:auto;
  }
  .dev-item{
    display:flex;justify-content:space-between;align-items:center;gap:12px;
    padding:6px 2px;font-size:12.5px;
    border-bottom:1px dashed #eef2f7;
    cursor:pointer;transition:.15s;
  }
  .dev-item:hover{background:#f6fef9;}
  .dev-item.sel{background:#f0fdf4;border-radius:6px;}
  .dev-item:last-child{border-bottom:0;}
  .dev-id{
    font-weight:600;color:var(--text);
    font-family:Consolas,monospace;letter-spacing:.3px;
  }
  .dev-ver{color:#64748b;font-variant-numeric:tabular-nums;}
  .dev-empty{font-size:12.5px;color:#94a3b8;text-align:center;padding:8px 0;}

  /* 固件类型 + 列表 */
  .rom-sec{margin-top:16px;}
  .rom-title{font-size:13px;color:#475569;margin-bottom:8px;}
  .rom-btns{display:flex;gap:8px;}
  .rom-btn{
    flex:1 1 0;height:34px;
    font-size:13px;font-family:inherit;font-weight:600;
    color:#475569;background:#fff;
    border:1px solid var(--line);border-radius:8px;
    cursor:pointer;transition:.15s;
  }
  .rom-btn:hover{background:#f0fdf4;border-color:#86efac;color:var(--green-d);}
  .rom-btn.active{background:#f0fdf4;border-color:#86efac;color:var(--green-d);}
  .fw-list{
    margin-top:10px;
    border:1px solid var(--line);border-radius:8px;
    background:#fcfdfe;padding:6px 10px;
    max-height:180px;overflow:auto;
  }
  .fw-item{
    display:flex;gap:10px;align-items:flex-start;
    padding:5px 4px;font-size:12.5px;
    border-bottom:1px dashed #eef2f7;
    cursor:pointer;border-radius:6px;transition:.15s;
  }
  .fw-item:hover{background:#f6fef9;}
  .fw-item.sel{background:#f0fdf4;color:var(--green-d);}
  .fw-item.sel .fw-name{font-weight:600;}
  .fw-item:last-child{border-bottom:0;}
  .fw-id{flex:0 0 26px;color:#94a3b8;font-variant-numeric:tabular-nums;}
  .fw-name{color:var(--text);word-break:break-all;}
  .fw-more{
    display:block;width:100%;margin-top:8px;height:30px;
    font-size:12.5px;font-family:inherit;
    color:var(--green-d);background:#f0fdf4;
    border:1px solid #bbf7d0;border-radius:6px;cursor:pointer;
  }
  .spin{
    flex:0 0 auto;width:16px;height:16px;border-radius:50%;
    border:2px solid #bbf7d0;border-top-color:var(--green);
    animation:spin .8s linear infinite;
  }
  .spin.done{
    animation:none;
    border-color:var(--green);
    background:var(--green);
  }
  @keyframes spin{to{transform:rotate(360deg);}}

  /* 微调面板 */
  .modal.wide{width:420px;}
  .dist-row{
    display:flex;align-items:center;gap:8px;
    margin-bottom:16px;font-size:12.5px;color:#64748b;
  }
  .dist-opts{display:flex;gap:6px;}
  .dist-opts .opt{
    min-width:42px;height:26px;
    font-size:12px;font-family:inherit;
    color:#475569;background:#fff;
    border:1px solid var(--line);border-radius:6px;
    cursor:pointer;transition:.15s;
  }
  .dist-opts .opt:hover{background:#f8fafc;}
  .dist-opts .opt.active{
    color:var(--green-d);background:#f0fdf4;border-color:#86efac;font-weight:600;
  }

  .pad{
    display:flex;align-items:center;justify-content:center;gap:26px;
    margin:2px 0 14px;
  }
  .pad-xy{
    display:grid;
    grid-template-columns:repeat(3,46px);
    grid-template-rows:repeat(3,38px);
    gap:6px;
  }
  .pad-z{display:flex;flex-direction:column;gap:6px;}
  .jog{
    width:46px;height:38px;
    font-size:12.5px;font-family:inherit;font-weight:600;
    color:#475569;background:#fff;
    border:1px solid var(--line);border-radius:8px;
    cursor:pointer;transition:.15s;
  }
  .pad-z .jog{width:52px;}
  .jog:hover{background:#f0fdf4;border-color:#86efac;color:var(--green-d);}
  .jog:active{background:#dcfce7;}
  .jog:disabled{opacity:.45;cursor:not-allowed;}

  .pos-line{
    text-align:center;font-size:12px;color:#94a3b8;
    font-variant-numeric:tabular-nums;margin-bottom:6px;
  }

  /* 坐标输入行 */
  .pos-row{
    display:flex;align-items:center;justify-content:center;gap:6px;
    margin:2px 0 10px;
  }
  .pos-field{
    display:inline-flex;align-items:center;gap:4px;
    font-size:12px;color:#64748b;
  }
  .pos-field input{
    width:62px;height:28px;padding:0 6px;
    font-size:12.5px;font-family:inherit;color:var(--text);
    border:1px solid var(--line);border-radius:6px;outline:none;
    font-variant-numeric:tabular-nums;transition:.15s;
  }
  .pos-field input:focus{
    border-color:var(--green);box-shadow:0 0 0 3px rgba(34,197,94,.15);
  }
  .pos-go{height:28px;padding:0 12px;font-size:12.5px;}
  .btn-mini{height:28px;padding:0 12px;font-size:12.5px;}

  /* 芯片信息 */
  .chip-info{
    margin-top:10px;
    border:1px solid var(--line);border-radius:8px;
    background:#fcfdfe;padding:8px 10px;font-size:12.5px;
  }
  .ci-row{display:flex;justify-content:space-between;gap:12px;padding:3px 0;}
  .ci-k{color:#94a3b8;}
  .ci-v{color:var(--text);font-family:Consolas,monospace;}
  .ci-ok{color:var(--green-d);font-weight:600;margin-bottom:6px;}
  .ci-bad{color:#dc2626;font-weight:600;margin-bottom:6px;}
  .ci-wait{color:#94a3b8;text-align:center;padding:4px 0;}

  .zero-line{
    margin-top:8px;text-align:center;font-size:12.5px;white-space:pre-line;line-height:1.7;
    color:var(--green-d);font-variant-numeric:tabular-nums;
  }
  .btn-row{display:flex;gap:8px;margin-top:10px;}
  .btn-row .btn{flex:1 1 0;}
  .move-hint{
    text-align:center;font-size:13px;color:var(--text);
    padding:6px 0 2px;min-height:20px;
  }
  .jog:disabled,.pos-field input:disabled{opacity:.4;cursor:not-allowed;background:#f1f5f9;}
  .go-acts{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:0 0 12px;}
  .go-acts .go-label{font-size:12.5px;color:#64748b;}
  .go-acts .board-align{margin-left:0;}
  .go-status{font-size:12.5px;color:var(--green-d);}
  .board-align.go-stop{background:#fef2f2;color:#dc2626;border:1px solid #fecaca;}
  .board-align.go-stop:hover{background:#fee2e2;}

  /* ---------- MQTT 设备面板 ---------- */
  .modal.mqtt{
    width:780px;max-width:calc(100vw - 40px);
    max-height:calc(100vh - 40px);
    display:flex;flex-direction:column;
  }
  .modal.mqtt .modal-body{overflow:auto;flex:1 1 auto;min-height:0;}
  .mqtt-sec{margin-bottom:14px;}
  .mqtt-sec h4{
    margin:0 0 8px;font-size:12.5px;color:#64748b;font-weight:600;letter-spacing:.3px;
  }
  .mqtt-cfg{display:flex;flex-wrap:wrap;gap:8px;align-items:center;}
  .mqtt-cfg input[type=text],
  .mqtt-cfg input[type=password],
  .mqtt-cfg input[type=number]{
    height:30px;padding:0 8px;font-size:12.5px;font-family:inherit;color:var(--text);
    background:#fff;border:1px solid var(--line);border-radius:6px;outline:none;
  }
  .mqtt-cfg input:focus{
    border-color:var(--green);box-shadow:0 0 0 3px rgba(34,197,94,.15);
  }
  .mqtt-cfg .w-host{width:180px;}
  .mqtt-cfg .w-port{width:74px;}
  .mqtt-cfg .w-user{width:110px;}
  .mqtt-cfg .w-pass{width:110px;}
  .mqtt-cfg label{
    display:inline-flex;align-items:center;gap:4px;
    font-size:12.5px;color:#64748b;
  }
  .mqtt-cfg button{
    height:30px;padding:0 12px;font-size:12.5px;font-family:inherit;
    border-radius:6px;border:1px solid var(--green);background:var(--green);
    color:#fff;font-weight:600;cursor:pointer;
  }
  .mqtt-cfg button:hover{background:var(--green-d);}
  .mqtt-state{display:flex;align-items:center;gap:8px;font-size:13px;color:#64748b;}
  .mqtt-dot{width:8px;height:8px;border-radius:50%;background:#cbd5e1;flex:0 0 auto;}
  .mqtt-dot.on{background:var(--green);box-shadow:0 0 0 3px rgba(34,197,94,.18);}
  .mqtt-dot.err{background:#ef4444;box-shadow:0 0 0 3px rgba(239,68,68,.15);}
  .mqtt-devices{display:flex;flex-wrap:wrap;gap:6px;min-height:28px;}
  .dev-hint{margin-top:6px;font-size:12px;color:#888;line-height:1.5;}
  .mqtt-dev{
    display:inline-flex;align-items:center;gap:6px;height:28px;padding:0 10px;
    font-size:12px;font-family:inherit;color:#475569;background:#fff;
    border:1px solid var(--line);border-radius:6px;cursor:pointer;
  }
  .mqtt-dev.active{
    border-color:var(--green);background:#f0fdf4;color:var(--green-d);font-weight:600;
  }
  .mqtt-dev i{width:6px;height:6px;border-radius:50%;background:#cbd5e1;}
  .mqtt-dev i.on{background:var(--green);}
  .mqtt-cmds{display:flex;flex-wrap:wrap;gap:6px;align-items:center;}
  .mqtt-cmds button{
    height:30px;padding:0 12px;font-size:12.5px;font-family:inherit;
    border-radius:6px;border:1px solid var(--line);background:#fff;color:#475569;cursor:pointer;
  }
  .mqtt-cmds button:hover{background:#f0fdf4;border-color:#86efac;color:var(--green-d);}
  .mqtt-cmds input{
    height:30px;padding:0 8px;font-size:12.5px;font-family:inherit;color:var(--text);
    background:#fff;border:1px solid var(--line);border-radius:6px;outline:none;
  }
  .mqtt-cmds input:focus{border-color:var(--green);box-shadow:0 0 0 3px rgba(34,197,94,.15);}
  .mqtt-res{
    min-height:18px;margin-top:8px;font-size:12px;color:#64748b;
    white-space:pre-wrap;word-break:break-all;
  }
  .mqtt-log{
    height:132px;overflow:auto;padding:8px 10px;
    background:#0f172a;border-radius:8px;
    font-family:Consolas,"Courier New",monospace;font-size:11.5px;line-height:1.55;
    color:#cbd5e1;white-space:pre-wrap;word-break:break-all;
  }
  .mqtt-log .t{color:#64748b;}
  .mqtt-log .up{color:#7dd3fc;}
  .mqtt-log .err{color:#fca5a5;}

  /* ---------- 配置 3D 打印机 ---------- */
  .prn-types{display:flex;gap:8px;margin-bottom:16px;}
  .prn-type{
    flex:1 1 0;height:34px;
    font-size:13px;font-family:inherit;font-weight:600;
    color:#475569;background:#fff;
    border:1px solid var(--line);border-radius:8px;
    cursor:pointer;transition:.15s;
  }
  .prn-type:hover:not(:disabled){background:#f0fdf4;border-color:#86efac;color:var(--green-d);}
  .prn-type.active{background:#f0fdf4;border-color:#86efac;color:var(--green-d);}
  .prn-type:disabled{opacity:.45;cursor:not-allowed;}
  .prn-tip{font-size:13px;color:var(--text);line-height:1.6;margin-bottom:4px;}
  .prn-tip span{display:block;font-size:12px;color:#94a3b8;}
  .prn-tip2{font-size:12.5px;color:#64748b;margin:14px 0 10px;}
  .prn-ok{color:var(--green-d);font-size:13px;text-align:center;padding:8px 0 2px;font-weight:600;}
  .prn-help{display:inline-block;margin:8px 0 0;font-size:12.5px;color:var(--green-d);
    cursor:pointer;text-decoration:underline;background:none;border:0;padding:0;font-family:inherit;}
  .prn-help:hover{color:var(--green);}
  #maskVideo{z-index:110;}
  .modal.video{width:min(860px,92vw);}
  .modal.video video{display:block;width:100%;max-height:70vh;background:#000;}

  /* ---------- 批量读取芯片信息：小板上的结果标记 + 底部状态条 ---------- */
  .cell-mark{
    position:absolute;top:6px;right:9px;
    font-size:20px;font-weight:800;line-height:1;
    cursor:default;
  }
  .cell-mark.ok{color:#16a34a;}
  .cell-mark.bad{color:#dc2626;}
  .cell-mark.run{color:#f59e0b;font-size:16px;animation:spacerBlink 1s ease-in-out infinite;}
  .scan-bar{
    position:fixed;left:50%;bottom:22px;transform:translateX(-50%);
    z-index:60;display:none;align-items:center;gap:14px;
    padding:10px 16px;background:#fff;color:var(--text);
    border:1px solid var(--line);border-radius:10px;
    box-shadow:0 8px 28px rgba(15,23,42,.18);
    font-size:13px;max-width:90vw;
  }
  .scan-bar.show{display:flex;}
  body.nav-on .board-cell{cursor:pointer;}
</style>
</head>
<body>

<!-- 四步流程 -->
<header class="flow">
  <button class="step" id="btnStart">
    <span class="no">1</span><span class="ico">🔌</span>
    <span class="ttl">连接烧录器</span><span class="sub" id="subStep1">未连接</span>
  </button>
  <span class="arrow">→</span>
  <button class="step" id="btnCfgPrinter">
    <span class="no">2</span><span class="ico">🖨️</span>
    <span class="ttl">连接3d打印机</span><span class="sub" id="subStep2">未连接</span>
  </button>
  <span class="arrow">→</span>
  <button class="step" id="btnPath" disabled>
    <span class="no">3</span><span class="ico">🧭</span>
    <span class="ttl">创建动作路径</span><span class="sub" id="subStep3">未创建</span>
  </button>
  <span class="arrow">→</span>
  <button class="step" id="btnAuto" disabled title="烧录所有小板（需先在对接弹窗点「确认已经对准」）">
    <span class="no">4</span><span class="ico">⚡</span>
    <span class="ttl">自动烧录/存储</span><span class="sub" id="subStep4">待对准</span>
  </button>
</header>

<!-- 内部触发器（由第 3 步卡片调用，不显示） -->
<div hidden>
  <button id="btnNewBoard"></button>
  <button id="btnAlign"></button>
</div>
<button class="mqtt-link" id="btnMqtt">MQTT 设备</button>

<!-- 中间操作区 -->
<main class="stage">
  <div class="placeholder" id="placeholder">
    <div class="big">🎯</div>
    <div>还没有目标板</div>
    <div class="hint">依次完成上方 ①→③ 步，在第 3 步创建目标板</div>
  </div>
</main>

<!-- 弹窗：请输入小板数量 -->
<div class="mask" id="mask">
  <div class="modal">
    <div class="modal-title">请输入小板数量</div>
    <div class="modal-body">
      <div class="field">
        <label for="cols">横向</label>
        <input id="cols" type="number" min="1" max="50" step="1" value="4" autocomplete="off">
      </div>
      <div class="field">
        <label for="rows">纵向</label>
        <input id="rows" type="number" min="1" max="50" step="1" value="4" autocomplete="off">
      </div>
    </div>
    <div class="err" id="err"></div>
    <div class="modal-foot">
      <button class="btn ghost" id="btnCancel">取消</button>
      <button class="btn primary" id="btnOk">确定</button>
    </div>
  </div>
</div>

<!-- 弹窗：输入板间距 -->
<div class="mask" id="maskDist">
  <div class="modal">
    <div class="modal-title" id="distTitle">输入板间距</div>
    <div class="modal-body">
      <div class="field">
        <label for="distVal">距离</label>
        <input id="distVal" type="number" step="0.1" min="0" max="1000"
               placeholder="0.0" autocomplete="off">
        <span class="unit">mm</span>
      </div>
    </div>
    <div class="err" id="errDist"></div>
    <div class="modal-foot">
      <button class="btn ghost" id="btnDistCancel">取消</button>
      <button class="btn primary" id="btnDistOk">确定</button>
    </div>
  </div>
</div>

<!-- 弹窗：配置 3D 打印机（依次：连接 → 归零 → 移到起点 → 装探针） -->
<div class="mask" id="maskPrinter">
  <div class="modal wide">
    <div class="modal-title" id="prnTitle">配置 3D 打印机</div>

    <!-- 步骤 0：填写并连接 -->
    <div class="modal-body" id="prnStepCfg">
      <div class="prn-types">
        <button class="prn-type active" data-p="a1">拓竹 A1</button>
        <button class="prn-type" data-p="v3" disabled title="暂不支持">创想 3V3</button>
      </div>

      <div class="prn-tip">
        请开启打印机局域网模式及开发者模式
        <span>（在打印机的 设置 -&gt; 局域网模式 中）</span>
      </div>
      <div class="prn-tip2">开启后请根据打印机局域网模式页面显示的内容，填写：</div>

      <div class="field">
        <label for="prnCode">密码</label>
        <input id="prnCode" type="text" placeholder="访问码" autocomplete="off">
      </div>
      <div class="field">
        <label for="prnHost">IP</label>
        <input id="prnHost" type="text" placeholder="192.168.1.100" autocomplete="off">
      </div>

      <div class="prn-tip2">请进入打印机的 设置 -&gt; 设备 页面，填写：</div>
      <div class="field">
        <label for="prnSn">序列号</label>
        <input id="prnSn" type="text" placeholder="设备序列号" autocomplete="off">
      </div>
      <button type="button" class="prn-help" id="btnPrnHelp">▶ 如何查找 序列号 / 局域网 IP / MQTT 密码？点击观看</button>

      <div class="err" id="prnErr"></div>
      <div class="prn-ok" id="prnOk" style="display:none;"></div>
    </div>

    <!-- 步骤 1：打印机坐标归零（原对位弹窗第 1 步） -->
    <div class="modal-body" id="prnStepHome" style="display:none">
      <button class="btn primary block" id="btnHome">打印机坐标归零</button>
      <button class="btn ghost block" id="btnSkipHome"
              style="margin-top:10px;">跳过</button>
    </div>

    <!-- 步骤 2：移动到起点（原对位弹窗第 2 步） -->
    <div class="modal-body" id="prnStepMove" style="display:none">
      <div class="align-steps" id="alignSteps"></div>
      <button class="btn primary block" id="btnHomeOk">停止运动后 点击我</button>
    </div>

    <!-- 步骤 3：安装烧录器到打印头（原对位弹窗第 3 步） -->
    <div class="modal-body" id="prnStepMount" style="display:none">
      <div class="mount-tips">
        <p>请捆绑 烧录器和探针到打印头上</p>
        <p>烧录器保持上电，并停在 设置 -&gt; MQTT 页面</p>
      </div>
      <button class="btn primary block" id="btnMountDone">已捆绑好，下一步</button>
    </div>

    <div class="modal-foot" id="prnFoot">
      <button class="btn ghost" id="btnPrnCancel">取消</button>
      <button class="btn primary" id="btnPrnOk">确定</button>
    </div>
  </div>
</div>

<!-- 弹窗：教程视频 -->
<div class="mask" id="maskVideo">
  <div class="modal video">
    <div class="modal-title">拓竹打印机：查找序列号 / 局域网 IP / MQTT 密码</div>
    <div class="modal-body" style="padding:10px 0 0;">
      <video id="helpVideo" controls preload="none"></video>
    </div>
    <div class="modal-foot">
      <button class="btn ghost" id="btnVideoClose">关闭</button>
    </div>
  </div>
</div>

<!-- 弹窗：开始 —— 选择烧录器 + 固件（读出存储的设置作为全流程默认值） -->
<div class="mask" id="maskStart">
  <div class="modal wide">
    <div class="modal-title">选择烧录器和固件</div>
    <div class="modal-body" id="alignStep0">
      <div class="mount-tips">
        <p>请给烧录器插入电源</p>
        <p>然后进入 设置 -&gt; MQTT，停在该页面</p>
      </div>
      <button class="btn primary block" id="btnMountOk">读取烧录器</button>
      <div class="dev-list" id="devList" style="display:none"></div>

      <!-- 固件类型选择 -->
      <div class="rom-sec" id="romSec" style="display:none">
        <div class="rom-title">烧录什么固件？</div>
        <div class="rom-btns">
          <button class="rom-btn" data-rom="stm8">STM8</button>
          <button class="rom-btn" data-rom="arm">ARM</button>
          <button class="rom-btn" data-rom="esp">ESP</button>
        </div>
        <div class="fw-list" id="fwList" style="display:none"></div>
        <div class="job-info" id="jobInfo" style="display:none"></div>
        <button class="btn primary block" id="btnFwNext"
                style="display:none;margin-top:12px;">下一步</button>
      </div>
    </div>
    <div class="modal-foot">
      <button class="btn ghost" id="btnStartSkip">跳过，手动设置</button>
    </div>
  </div>
</div>

<!-- 弹窗：对接触点（归零/移到起点/装探针已移到「连接 3D 打印机」里，这里只剩手动微调） -->
<div class="mask" id="maskAlign">
  <div class="modal wide">
    <div class="modal-title" id="alignTitle">对位触点</div>

    <!-- 手动微调（第 4 步） -->
    <div class="modal-body" id="alignStep4" style="display:none">
      <div class="dist-row">
        <span>移动距离</span>
        <div class="dist-opts" id="distOpts">
          <button class="opt" data-d="0.5">0.5</button>
          <button class="opt active" data-d="1">1</button>
          <button class="opt" data-d="5">5</button>
          <button class="opt" data-d="10">10</button>
        </div>
        <span>mm</span>
      </div>

      <div class="pad">
        <div class="pad-xy">
          <button class="jog" data-axis="y" data-dir="1"  style="grid-area:1/2">Y+</button>
          <button class="jog" data-axis="x" data-dir="-1" style="grid-area:2/1">X-</button>
          <button class="jog" data-axis="x" data-dir="1"  style="grid-area:2/3">X+</button>
          <button class="jog" data-axis="y" data-dir="-1" style="grid-area:3/2">Y-</button>
        </div>
        <div class="pad-z">
          <button class="jog" data-axis="z" data-dir="1">Z+</button>
          <button class="jog" data-axis="z" data-dir="-1">Z-</button>
        </div>
      </div>

      <div class="pos-row">
        <label class="pos-field">X <input id="posX" type="number" step="0.1" min="0" max="256" value="20.0"></label>
        <label class="pos-field">Y <input id="posY" type="number" step="0.1" min="0" max="256" value="20.0"></label>
        <label class="pos-field">Z <input id="posZ" type="number" step="0.1" min="0" max="256" value="120.0"></label>
        <button class="btn primary pos-go" id="btnPosGo">确定</button>
      </div>
      <div class="move-hint" id="moveHint">请移动到 #1 号板的刷机触点上</div>

      <!-- 零点记录 + 对角板检查 -->
      <div class="dist-row" style="display:none;">
        <span>小板步距</span>
        <label class="pos-field">X <input id="stepX" type="number" step="0.1" min="0" placeholder="mm"></label>
        <label class="pos-field">Y <input id="stepY" type="number" step="0.1" min="0" placeholder="mm"></label>
        <span>mm</span>
      </div>
      <div class="dist-row">
        <span>Z 抬升</span>
        <label class="pos-field"><input id="liftZ" type="number" step="0.1" min="1" max="200" value="20"></label>
        <span>mm</span>
      </div>
      <div class="dist-row">
        <span>压紧高度</span>
        <label class="pos-field"><input id="pressH" type="number" step="0.1" min="0.1" max="20" value="1.8"></label>
        <span>mm</span>
        <button class="btn primary btn-mini" id="btnPress" style="margin-left:auto;" disabled>下压</button>
      </div>
      <button class="btn primary block" id="btnSetZero">1#板位 确定已对准触点</button>
      <div class="zero-line" id="zeroLine" style="display:none;"></div>
      <div class="btn-row" style="display:none;">
        <button class="btn ghost sel" id="btnBackZero">1#板位</button>
        <button class="btn ghost" id="btnCorner">N#对角板位</button>
      </div>
      <button class="btn ghost block" id="btnTraverse" style="display:none;">遍历所有触点</button>
      <button class="btn ghost block" id="btnNextBoard" style="display:none;">下一小板</button>

      <button class="btn primary block" id="btnScanAll" style="display:none;">读取所有小板芯片信息</button>
      <button class="btn ghost block" id="btnChipInfo" style="margin-top:10px;">获取芯片信息</button>
      <div class="chip-info" id="chipInfo" style="display:none"></div>

      <div class="chip-info" id="pushInfo" style="display:none"></div>
    </div>

    <div class="modal-foot">
      <button class="btn ghost" id="btnAlignClose">关闭</button>
      <button class="btn primary" id="btnPushJob" style="display:none">确认已经对准</button>
    </div>
  </div>
</div>

<!-- 弹窗：MQTT 设备 -->
<div class="mask" id="maskMqtt">
  <div class="modal mqtt">
    <div class="modal-title">MQTT 设备</div>
    <div class="modal-body">
      <div class="mqtt-sec">
        <h4>服务器</h4>
        <div class="mqtt-cfg">
          <input id="mqttHost" class="w-host" type="text" placeholder="broker 地址，如 192.168.31.100">
          <input id="mqttPort" class="w-port" type="number" min="1" max="65535" value="1883">
          <input id="mqttUser" class="w-user" type="text" placeholder="用户名（可选）">
          <input id="mqttPass" class="w-pass" type="password" placeholder="密码（留空不改）">
          <label><input id="mqttTls" type="checkbox"> TLS</label>
          <button id="btnMqttSave">保存并连接</button>
        </div>
      </div>

      <div class="mqtt-sec">
        <div class="mqtt-state">
          <span class="mqtt-dot" id="mqttDot"></span>
          <span id="mqttStateText">未配置</span>
        </div>
      </div>

      <div class="mqtt-sec">
        <h4>设备（点击选择）</h4>
        <div class="mqtt-devices" id="mqttDevices">
          <span style="font-size:12px;color:#94a3b8">暂无设备，设备连上同一 broker 后会出现在这里</span>
        </div>
        <div class="mqtt-cmds" style="margin-top:8px">
          <input id="mqttDevId" type="text" placeholder="设备 ID（9 位）" style="width:170px">
          <span style="font-size:12px;color:#94a3b8">点上方设备可填入，也可手动输入</span>
        </div>
      </div>

      <div class="mqtt-sec">
        <h4>命令</h4>
        <div class="mqtt-cmds">
          <button data-mqtt-cmd="getV">getV</button>
          <button data-mqtt-cmd="esp-list">esp-list</button>
          <button data-mqtt-cmd="arm-list">arm-list</button>
          <button data-mqtt-cmd="esp-info">esp-info</button>
          <button data-mqtt-cmd="esp-write">烧录</button>
          <button data-mqtt-cmd="custom">自定义…</button>
          <input id="mqttListStart" type="number" min="1" value="1" style="width:64px" title="列表起始编号 / 烧录 listID">
        </div>
        <div class="mqtt-res" id="mqttResult"></div>
      </div>

      <div class="mqtt-sec">
        <h4>消息（pgm/s）</h4>
        <div class="mqtt-log" id="mqttLog"></div>
      </div>
    </div>
    <div class="modal-foot">
      <button class="btn ghost" id="btnMqttClear">清空日志</button>
      <button class="btn ghost" id="btnMqttClose">关闭</button>
    </div>
  </div>
</div>

<!-- 批量读取芯片信息：进度条（弹窗隐藏后仍可停止） -->
<div class="scan-bar" id="scanBar">
  <span id="scanText"></span>
  <button class="btn ghost btn-mini" id="btnScanStop">停止</button>
</div>

<script>
(function(){
  const btnNew  = document.getElementById('btnNewBoard');
  const mask    = document.getElementById('mask');
  const inpCols = document.getElementById('cols');
  const inpRows = document.getElementById('rows');
  const errBox  = document.getElementById('err');
  const ph      = document.getElementById('placeholder');

  // 高度 / 压紧高度默认值（界面不再输入；压紧高度仅作弹窗默认值，单位 mm）
  let heights = { h: 16.6, p: 1.8 };

  /* ---------- 配置 3D 打印机 ---------- */
  const btnCfgPrinter = document.getElementById('btnCfgPrinter');
  const maskPrinter   = document.getElementById('maskPrinter');
  const prnCode  = document.getElementById('prnCode');
  const prnHost  = document.getElementById('prnHost');
  const prnSn    = document.getElementById('prnSn');
  const prnErr   = document.getElementById('prnErr');
  const prnOkBox = document.getElementById('prnOk');
  const btnPrnOk = document.getElementById('btnPrnOk');

  // 打印机弹窗内部的分步面板：0=填写连接  1=归零  2=移到起点  3=装探针
  const prnTitle     = document.getElementById('prnTitle');
  const prnStepCfg   = document.getElementById('prnStepCfg');
  const prnStepHome  = document.getElementById('prnStepHome');
  const prnStepMove  = document.getElementById('prnStepMove');
  const prnStepMount = document.getElementById('prnStepMount');
  const prnFoot      = document.getElementById('prnFoot');

  const PRN_TITLES = ['配置 3D 打印机', '打印机坐标归零',
                      '移动到起始位置', '安装烧录器与探针'];

  function showPrnStep(n){
    prnTitle.textContent       = PRN_TITLES[n] || PRN_TITLES[0];
    prnStepCfg.style.display   = (n === 0) ? '' : 'none';
    prnStepHome.style.display  = (n === 1) ? '' : 'none';
    prnStepMove.style.display  = (n === 2) ? '' : 'none';
    prnStepMount.style.display = (n === 3) ? '' : 'none';
    prnFoot.style.display      = (n === 0) ? '' : 'none';
  }

  // 已连上打印机但还没走完 归零→装探针：直接接着走，不用重新填访问码
  function startPrnSeq(){
    prnErr.textContent = '';
    prnOkBox.style.display = 'none';
    showPrnStep(1);
    maskPrinter.classList.add('show');
  }

  let printerType = 'a1';
  let preAlignDone = false;      // 归零 → 移到起点 → 捆绑探针 是否已完成

  function closePrinterCfg(){
    maskPrinter.classList.remove('show');
    showPrnStep(0);              // 下次打开从「填写连接」开始
  }

  // 教程视频弹窗
  const maskVideo = document.getElementById('maskVideo');
  const helpVideo = document.getElementById('helpVideo');
  function closeVideo(){
    helpVideo.pause();
    helpVideo.removeAttribute('src');
    helpVideo.load();
    maskVideo.classList.remove('show');
  }
  document.getElementById('btnPrnHelp').addEventListener('click', function(){
    helpVideo.src = '/files/3d1.mp4';
    maskVideo.classList.add('show');
    helpVideo.play().catch(function(){});
  });
  document.getElementById('btnVideoClose').addEventListener('click', closeVideo);
  maskVideo.addEventListener('mousedown', function(e){
    if(e.target === maskVideo) closeVideo();
  });

  // 四步流程卡片状态
  const flowSt = { s1:false, s2:false, s4:false };

  function refreshFlow(){
    const s3Done = !!boardInfo && alignReady();
    const defs = [
      { id:'btnStart',      sub:'subStep1', done:flowSt.s1, locked:false,
        text: flowSt.s1 ? '已就绪' : '未连接' },
      { id:'btnCfgPrinter', sub:'subStep2', done:flowSt.s2, locked:false,
        text: flowSt.s2 ? (preAlignDone ? '已连接 · 已归零' : '已连接') : '未连接' },
      { id:'btnPath',       sub:'subStep3', done:s3Done,     locked:!flowSt.s2,
        text: !boardInfo ? '未创建'
            : (boardInfo.cols + '×' + boardInfo.rows +
               (s3Done ? ' · 触点已算出'
                       : ' · 待对位 ' + (1 + (boardInfo.cols > 1 ? 1 : 0) + (boardInfo.rows > 1 ? 1 : 0)) + ' 个触点')) },
      { id:'btnAuto',       sub:'subStep4', done:false,      locked:!flowSt.s4,
        text: flowSt.s4 ? '可烧录' : '待对准' }
    ];
    let activeSet = false;
    defs.forEach(function(d){
      const el = document.getElementById(d.id);
      const sub = document.getElementById(d.sub);
      if(!el) return;
      el.disabled = d.locked;
      el.classList.toggle('done', d.done);
      const isActive = !d.done && !d.locked && !activeSet;
      if(isActive) activeSet = true;
      el.classList.toggle('active', isActive);
      if(sub) sub.textContent = d.text;
    });
  }

  // 打印机连接成功后解锁第 3 步
  function showMainMenu(){
    flowSt.s2 = true;
    updateAlignBtn();
    refreshFlow();
  }

  btnCfgPrinter.addEventListener('click', async function(){
    // 已连上但还没走完 归零→装探针：直接接续，不必重新填密码
    if(flowSt.s2 && !preAlignDone){ startPrnSeq(); return; }

    prnErr.textContent = '';
    prnOkBox.style.display = 'none';
    showPrnStep(0);
    maskPrinter.classList.add('show');

    try{
      const r = await fetch('/api/printer/config');
      const j = await r.json();
      if(j.ok && j.printer){
        prnHost.value = j.printer.host || '';
        prnSn.value   = j.printer.sn || '';
        prnCode.placeholder = j.printer.code_set ? '已保存（重新填写可修改）' : '访问码';
      }
    }catch(e){ /* 忽略 */ }
    prnHost.focus();
  });

  document.getElementById('btnPrnCancel').addEventListener('click', closePrinterCfg);
  maskPrinter.addEventListener('mousedown', function(e){
    if(e.target === maskPrinter) closePrinterCfg();
  });

  document.querySelectorAll('.prn-type').forEach(function(b){
    b.addEventListener('click', function(){
      if(b.disabled) return;
      document.querySelectorAll('.prn-type').forEach(function(x){
        x.classList.toggle('active', x === b);
      });
      printerType = b.dataset.p;
    });
  });

  btnPrnOk.addEventListener('click', async function(){
    prnErr.textContent = '';
    prnOkBox.style.display = 'none';

    const code = prnCode.value.trim();
    const host = prnHost.value.trim();
    const sn   = prnSn.value.trim();

    if(!code || !host || !sn){
      prnErr.textContent = '请填写密码、IP 和序列号';
      return;
    }

    btnPrnOk.disabled = true;
    btnPrnOk.textContent = '连接中…';

    try{
      const r = await fetch('/api/printer/config', {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body: JSON.stringify({type: printerType, code: code, host: host, sn: sn})
      });
      const j = await r.json();

      if(!j.ok){
        prnErr.textContent = j.error || '连接失败';
        return;
      }

      prnOkBox.style.display = '';
      prnOkBox.textContent = '已连接';
      showMainMenu();
      // 连接成功后不再直接关闭，接着做「归零 → 移到起点 → 装探针」
      setTimeout(function(){
        if(maskPrinter.classList.contains('show')) showPrnStep(1);
      }, 900);
    }catch(err){
      prnErr.textContent = '请求失败：' + err;
    }finally{
      btnPrnOk.disabled = false;
      btnPrnOk.textContent = '确定';
    }
  });

  /* ---------- 板间距状态 ---------- */
  const SVG_NS   = 'http://www.w3.org/2000/svg';
  const maskDist = document.getElementById('maskDist');
  const inpDist  = document.getElementById('distVal');
  const errDist  = document.getElementById('errDist');
  const distTitle= document.getElementById('distTitle');

  /* ---------- 对接触点 ---------- */
  const btnAlign  = document.getElementById('btnAlign');
  const maskAlign = document.getElementById('maskAlign');
  const alignS0   = document.getElementById('alignStep0');
  const alignS4   = document.getElementById('alignStep4');
  const alignTitle= document.getElementById('alignTitle');
  const posX      = document.getElementById('posX');
  const posY      = document.getElementById('posY');
  const posZ      = document.getElementById('posZ');
  const btnPosGo  = document.getElementById('btnPosGo');
  const btnChip   = document.getElementById('btnChipInfo');
  const chipInfo  = document.getElementById('chipInfo');
  const btnPushJob= document.getElementById('btnPushJob');
  const pushInfo  = document.getElementById('pushInfo');
  const stepXEl   = document.getElementById('stepX');
  const stepYEl   = document.getElementById('stepY');
  const pressHEl  = document.getElementById('pressH');
  const btnPress  = document.getElementById('btnPress');
  const btnZero   = document.getElementById('btnSetZero');
  const zeroLine  = document.getElementById('zeroLine');
  const btnCorner = document.getElementById('btnCorner');
  const btnBackZero = document.getElementById('btnBackZero');
  const liftZEl   = document.getElementById('liftZ');
  const btnTraverse = document.getElementById('btnTraverse');
  const btnNextBoard = document.getElementById('btnNextBoard');
  const devList   = document.getElementById('devList');
  const btnMount  = document.getElementById('btnMountOk');
  const romSec    = document.getElementById('romSec');
  const fwList    = document.getElementById('fwList');
  const btnFwNext = document.getElementById('btnFwNext');
  const btnMountDone = document.getElementById('btnMountDone');
  const jobInfoEl = document.getElementById('jobInfo');

  // ---- 开头弹窗：选烧录器 + 固件 ----
  const maskStart = document.getElementById('maskStart');
  function openStart(){ maskStart.classList.add('show'); }
  function closeStart(){ maskStart.classList.remove('show'); }
  document.getElementById('btnStart').addEventListener('click', openStart);
  document.getElementById('btnStartSkip').addEventListener('click', closeStart);
  openStart();                       // 页面一打开就先选烧录器和固件

  let selectedDev = null;
  let selectedFw  = null;
  let storedJob   = null;     // 固件已存储的 .job 设置（job-get 读出；null = 没有/未读）
  let fwRom       = '';
  let fwAll       = 0;
  let fwItems     = [];
  const moveHint  = document.getElementById('moveHint');
  const distOpts  = document.getElementById('distOpts');

  // 对接触点的安全起始位置
  const SAFE_Z  = 120;
  const START_X = 20;
  const START_Y = 20;

  let alignPhase = 1;                        // 1=归零中  2=移动到起点中
  let pos        = { x: START_X, y: START_Y, z: SAFE_Z };
  let zeroPos    = null;                     // 1# 小板触点（矩阵左上）
  let hEndPos    = null;                     // 横向最后一块小板的触点
  let cornerPos  = null;                     // 矩阵最后一块（右下角）小板的触点
  let alignTarget = 'first';                 // 当前对位目标：'first' | 'hlast' | 'tlast'
  let yLocked     = false;                   // 对位同一行小板时锁定 Y 轴
  let selBoard   = 'first';                  // 兼容旧隐藏按钮的逻辑
  let moving     = false;
  let traversing = false;
  let traverseStop = false;
  let boardIdx   = 0;                        // 当前小板序号（蛇形顺序，0 起；位置匹配不上时的兜底）
  let moveDist   = 1;                        // mm

  function liftH(){
    const v = parseFloat(liftZEl ? liftZEl.value : '');
    return (isFinite(v) && v > 0) ? v : 20;
  }

  function sleep(ms){
    return new Promise(function(res){ setTimeout(res, ms); });
  }

  let boardInfo   = null;
  let gaps        = { h: null, v: null };   // 单位 mm，保留 1 位小数
  let editingAxis = null;
  let wrapRO      = null;                   // 监听板阵尺寸变化

  function openModal(){
    errBox.textContent = '';
    if(boardInfo){
      inpCols.value = boardInfo.cols;
      inpRows.value = boardInfo.rows;
    }
    mask.classList.add('show');
    inpCols.focus();
    inpCols.select();
  }
  function closeModal(){
    mask.classList.remove('show');
  }

  btnNew.addEventListener('click', openModal);

  // 第 3 步卡片：没有目标板→创建；有板→继续未完成的对位；右键→重建目标板
  const btnPath = document.getElementById('btnPath');
  btnPath.title = '右键：重建目标板';
  btnPath.addEventListener('click', function(){
    if(!boardInfo){ btnNew.click(); return; }
    openAlignTarget(nextPendingTarget() || 'first');
  });
  btnPath.addEventListener('contextmenu', function(e){
    e.preventDefault();
    if(!btnPath.disabled) btnNew.click();
  });
  refreshFlow();
  document.getElementById('btnCancel').addEventListener('click', closeModal);

  // 点遮罩空白处关闭
  mask.addEventListener('mousedown', function(e){
    if(e.target === mask) closeModal();
  });
  // ESC 关闭
  document.addEventListener('keydown', function(e){
    if(e.key !== 'Escape') return;
    if(maskPrinter.classList.contains('show')) closePrinterCfg();
    else if(maskStart.classList.contains('show')) closeStart();
    else if(maskAlign.classList.contains('show')) closeAlign();
    else if(maskDist.classList.contains('show')) closeDist();
    else if(mask.classList.contains('show')) closeModal();
  });
  // 回车 = 确定
  [inpCols, inpRows].forEach(function(el){
    el.addEventListener('keydown', function(e){
      if(e.key === 'Enter') document.getElementById('btnOk').click();
    });
  });

  document.getElementById('btnOk').addEventListener('click', async function(){
    const cols = parseInt(inpCols.value, 10);
    const rows = parseInt(inpRows.value, 10);

    if(!Number.isInteger(cols) || !Number.isInteger(rows)){
      errBox.textContent = '请输入整数';
      return;
    }
    if(cols < 1 || rows < 1){
      errBox.textContent = '数量必须大于 0';
      return;
    }
    if(cols > 50 || rows > 50){
      errBox.textContent = '单项最大 50';
      return;
    }

    try{
      const r = await fetch('/api/board', {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({
          cols:cols, rows:rows,
          height:heights.h, press_height:heights.p
        })
      });
      const j = await r.json();
      if(!j.ok){
        errBox.textContent = j.error || '创建失败';
        return;
      }
      renderBoard(j.board);
      closeModal();
    }catch(err){
      errBox.textContent = '请求失败：' + err;
    }
  });

  /* ================= 板间距标注 ================= */

  function openDist(axis){
    editingAxis = axis;
    errDist.textContent = '';
    distTitle.textContent = (axis === 'h') ? '输入横向板间距' : '输入纵向板间距';
    const cur = gaps[axis];
    inpDist.value = (cur === null) ? '' : cur.toFixed(1);
    maskDist.classList.add('show');
    inpDist.focus();
    inpDist.select();
  }

  function closeDist(){
    maskDist.classList.remove('show');
  }

  function paintGaps(){
    document.querySelectorAll('.spacer-tag').forEach(function(el){
      const v = gaps[el.dataset.axis];
      el.innerHTML = (v === null)
        ? '<span class="ph">点击输入</span>'
        : '<span class="val">' + v.toFixed(1) + '</span> mm';
    });
  }

  // 不再要求录入板间距：清空旧标注，只刷新对位按钮状态
  function buildGaps(){
    const svg  = document.getElementById('overlay');
    const tags = document.getElementById('tags');
    if(svg)  svg.innerHTML  = '';
    if(tags) tags.innerHTML = '';
    if(boardInfo) updateAlignBtn();
  }

  /* 以下为旧板间距绘制逻辑（保留函数体但不再调用） */
  function buildSpacerMarks_unused(){
    const b    = boardInfo;
    const wrap = document.getElementById('boardWrap');
    const svg  = document.getElementById('overlay');
    const tags = document.getElementById('tags');
    if(!b || !wrap || !svg || !tags) return;

    svg.innerHTML  = '';
    tags.innerHTML = '';

    const wr = wrap.getBoundingClientRect();
    if(wr.width < 2) return;

    // 取某个格子里第 idx 个触点的中心（相对 wrap）
    function dot(row, col, idx){
      const cell = wrap.querySelector(
        '.board-cell[data-row="' + row + '"][data-col="' + col + '"]');
      if(!cell) return null;
      const ds = cell.querySelectorAll('.contact');
      if(ds.length <= idx) return null;
      const r = ds[idx].getBoundingClientRect();
      return { x: r.left - wr.left + r.width / 2,
               y: r.top  - wr.top  + r.height / 2 };
    }

    // 取某个格子的位置（相对 wrap）
    function cellBox(row, col){
      const cell = wrap.querySelector(
        '.board-cell[data-row="' + row + '"][data-col="' + col + '"]');
      if(!cell) return null;
      const r = cell.getBoundingClientRect();
      return { left:r.left - wr.left, top:r.top - wr.top,
               width:r.width, height:r.height };
    }

    function poly(points, axis){
      const pts = points.map(function(p){ return p[0] + ',' + p[1]; }).join(' ');
      const done = (gaps[axis] !== null);

      // 视觉细线（未完成时闪烁）
      const s = document.createElementNS(SVG_NS, 'polyline');
      s.setAttribute('points', pts);
      s.setAttribute('class', done ? 'spacer done' : 'spacer');
      svg.appendChild(s);

      // 透明加粗热区，方便点中
      const h = document.createElementNS(SVG_NS, 'polyline');
      h.setAttribute('points', pts);
      h.setAttribute('class', 'spacer-hot');
      h.addEventListener('click', function(){ openDist(axis); });
      svg.appendChild(h);
    }

    function label(x, y, axis, tf){
      const d = document.createElement('div');
      d.className = 'spacer-tag';
      d.dataset.axis = axis;
      d.style.left = x + 'px';
      d.style.top  = y + 'px';
      d.style.transform = tf;
      d.addEventListener('click', function(){ openDist(axis); });
      tags.appendChild(d);
    }

    // ---- 横向：第 1 行第 1 块 vs 第 2 块 的第 1 个触点 ----
    if(b.cols >= 2){
      const a = dot(0, 0, 0);
      const c = dot(0, 1, 0);
      if(a && c){
        const ly = a.y - 10;                      // 线放在触点上方，不压住触点
        poly([[a.x, ly], [c.x, ly]], 'h');
        label((a.x + c.x) / 2, a.y + 12, 'h', 'translate(-50%,0)');
      }
    }

    // ---- 纵向：等横向输入完成（或没有横向）后才出现 ----
    const hReady = (b.cols < 2) || (gaps.h !== null);
    if(b.rows >= 2 && hReady){
      const a   = dot(0, 0, 0);
      const c   = dot(1, 0, 0);
      if(a && c){
        // 竖线位于触点的左侧
        const lineX = a.x - 8;
        poly([[lineX, a.y], [lineX, c.y]], 'v');
        label(lineX + 8, (a.y + c.y) / 2, 'v', 'translate(0,-50%)');
      }
    }

    paintGaps();
    updateAlignBtn();
  }

  document.getElementById('btnDistCancel').addEventListener('click', closeDist);
  maskDist.addEventListener('mousedown', function(e){
    if(e.target === maskDist) closeDist();
  });
  inpDist.addEventListener('keydown', function(e){
    if(e.key === 'Enter') document.getElementById('btnDistOk').click();
  });
  document.getElementById('btnDistOk').addEventListener('click', function(){
    const raw = inpDist.value.trim();
    const v = parseFloat(raw);
    if(raw === '' || !isFinite(v)){
      errDist.textContent = '请输入数字';
      return;
    }
    if(v < 0 || v > 1000){
      errDist.textContent = '范围 0 ~ 1000 mm';
      return;
    }
    gaps[editingAxis] = Math.round(v * 10) / 10;   // 保留 1 位小数
    closeDist();
    buildGaps();   // 重绘：横向确认后纵向标注才会出现
  });

  window.addEventListener('resize', function(){
    if(boardInfo) buildGaps();
  });

  /* ---------- 对接触点逻辑（1# / 横向最后 / 矩阵最后 三点标定） ---------- */
  function alignReady(){
    if(!boardInfo || !zeroPos) return false;
    const hOk = (boardInfo.cols < 2) || !!hEndPos;
    const tOk = (boardInfo.rows < 2) || !!cornerPos;
    return hOk && tOk;
  }

  // 下一个还没对位的小板：1# → 横向最后 → 矩阵最后
  function nextPendingTarget(){
    if(!boardInfo) return null;
    if(!zeroPos) return 'first';
    if(boardInfo.cols > 1 && !hEndPos) return 'hlast';
    if(boardInfo.rows > 1 && !cornerPos) return 'tlast';
    return null;
  }

  function targetLabel(t){
    if(!boardInfo) return 'N';
    if(t === 'hlast') return String(boardInfo.cols);
    if(t === 'tlast') return String(boardInfo.total);
    return '1';
  }

  // 打开手动微调弹窗，指定要对位的小板
  function openAlignTarget(t){
    if(!boardInfo){ btnNew.click(); return; }
    alignTarget = t;
    const lockY = (t === 'hlast');         // 同一行的横向最后一块：只允许 X/Z 移动
    setYLock(lockY);
    if(alignTitle) alignTitle.textContent = '对位 ' + targetLabel(t) + '# 触点';
    updateAlignLabels();
    updatePressBtn();
    showAlignStep(4);
    alignPhase = 1;
    setMoveHint(alignMoveHint());
    maskAlign.classList.add('show');
    if(lockY || t === 'tlast') liftZForAlign();
  }

  // Y 轴锁定：对位同一行（ Y 相同）的小板时只允许 X / Z 移动
  function setYLock(lock){
    yLocked = !!lock;
    document.querySelectorAll('.jog[data-axis="y"]').forEach(function(b){
      b.disabled = yLocked;
    });
    if(posY){
      posY.disabled = yLocked;
      posY.title = yLocked ? '对位同一行小板时 Y 轴已锁定' : '';
    }
  }

  // 打开「横向最后」对位时：先把 Z 抬高再沿 X 移动，避免拖刷
  async function liftZForAlign(){
    const zUp = Math.min(256, Math.round((pos.z + liftH()) * 10) / 10);
    if(!(zUp > pos.z)) return;
    try{
      const j = await sendGcode('G90\nG1 Z' + zUp + ' F1200');
      if(j.ok){
        pos.z = zUp;
        syncPosInputs();
        setMoveHint('已抬高 Z 到 ' + zUp.toFixed(1) + ' mm。' + alignMoveHint());
      }
    }catch(err){ /* 打印机未连接时忽略：仍可手动移动 */ }
  }

  function alignMoveHint(){
    if(alignTarget === 'hlast') return 'Y 轴已锁定：请沿 X 移动到横向最后一块小板的触点，微调后点「确定已对准触点」';
    if(alignTarget === 'tlast') return '请移动到矩阵最后一块小板的触点，微调后点「确定已对准触点」';
    return '请移动到 1# 小板的刷机触点上，微调后点「确定已对准触点」';
  }

  function updateAlignBtn(){
    const b = boardInfo;
    const hNeed = !!b && b.cols > 1;
    const tNeed = !!b && b.rows > 1;

    const btn1 = document.getElementById('btnAlign1');
    const btnH = document.getElementById('btnAlignH');
    const btnT = document.getElementById('btnAlignT');

    if(btn1){
      btn1.textContent = '对位 1# 小板';
      btn1.disabled = !b;
      btn1.classList.toggle('done', !!zeroPos);
    }
    if(btnH){
      btnH.style.display = hNeed ? '' : 'none';
      btnH.textContent = '对位 ' + (b ? b.cols : 'N') + '# 小板';
      btnH.disabled = !(hNeed && zeroPos);
      btnH.classList.toggle('done', !!hEndPos);
    }
    if(btnT){
      btnT.style.display = tNeed ? '' : 'none';
      btnT.textContent = '对位 ' + (b ? b.total : 'N') + '# 小板';
      btnT.disabled = !(tNeed && zeroPos && (!hNeed || hEndPos));
      btnT.classList.toggle('done', !!cornerPos);
    }

    // 三点全部对位完：显示「前往」按钮
    const goActs = document.getElementById('alignGoActs');
    if(goActs) goActs.style.display = alignReady() ? '' : 'none';
    const goH = document.getElementById('btnGoH');
    if(goH) goH.style.display = hNeed ? '' : 'none';
    const goT = document.getElementById('btnGoT');
    if(goT) goT.style.display = tNeed ? '' : 'none';

    updateAlignLabels();
    refreshFlow();
  }

  // 对位弹窗现在只剩「手动微调」一步（归零/移到起点/装探针已移到打印机弹窗）
  function showAlignStep(n){
    alignS4.style.display = (n === 4) ? '' : 'none';
    btnPushJob.style.display = (n === 4) ? '' : 'none';
  }

  // 步骤 0 复位：清掉已选烧录器 / 固件 / 已读出的存储设置
  function resetPick(){
    selectedDev = null;
    selectedFw  = null;
    storedJob   = null;
    fwRom       = '';
    fwAll       = 0;
    fwItems     = [];
    if(devList){
      devList.style.display = 'none';
      devList.innerHTML = '';
    }
    if(btnMount){
      btnMount.disabled = false;
      btnMount.textContent = '读取烧录器';
    }
    document.querySelectorAll('.rom-btn').forEach(function(b){
      b.classList.remove('active');
    });
    if(romSec)    romSec.style.display = 'none';
    if(btnFwNext) btnFwNext.style.display = 'none';
    if(jobInfoEl){
      jobInfoEl.style.display = 'none';
      jobInfoEl.innerHTML = '';
    }
    if(fwList){
      fwList.style.display = 'none';
      fwList.innerHTML = '';
    }
  }

  function closeAlign(){
    maskAlign.classList.remove('show');
    showAlignStep(4);
    alignPhase = 1;
    setYLock(false);
    // 不清理已记录的对位点：关闭后可以继续对位下一个小板
    resetAlignSteps();
    flowSt.s4 = false;
    refreshFlow();
  }

  /* ---- 三点对位：选中态、记录、反算步距 ---- */
  function cornerNo(){ return boardInfo ? boardInfo.total : 'N'; }

  function updateAlignLabels(){
    if(btnZero) btnZero.textContent = targetLabel(alignTarget) + '#小板位 确定已对准触点';
    if(btnBackZero) btnBackZero.classList.toggle('sel', alignTarget === 'first');
    if(btnCorner)   btnCorner.classList.toggle('sel', alignTarget === 'tlast');
  }

  // 当前对位目标已记录的触点（下压高度以它为准）
  function curRef(){
    if(alignTarget === 'hlast' && hEndPos) return hEndPos;
    if(alignTarget === 'tlast' && cornerPos) return cornerPos;
    return zeroPos;
  }

  function renderZeroLine(){
    if(!zeroLine) return;
    if(!zeroPos && !hEndPos && !cornerPos){
      zeroLine.style.display = 'none';
      zeroLine.textContent = '';
      return;
    }
    const f = function(p){
      return 'X ' + p.x.toFixed(1) + '  Y ' + p.y.toFixed(1) + '  Z ' + p.z.toFixed(1);
    };
    const lines = [];
    if(zeroPos)   lines.push('1# 触点  ' + f(zeroPos));
    if(hEndPos)   lines.push((boardInfo ? boardInfo.cols : 'N') + '# 触点（横向最后）  ' + f(hEndPos));
    if(cornerPos) lines.push(cornerNo() + '# 触点（矩阵最后）  ' + f(cornerPos));
    if((zeroPos && hEndPos) || (zeroPos && cornerPos)){
      const sxv = stepXEl ? parseFloat(stepXEl.value) : NaN;
      const syv = stepYEl ? parseFloat(stepYEl.value) : NaN;
      if(isFinite(sxv) || isFinite(syv)){
        lines.push('小板步距  X ' + (isFinite(sxv) ? sxv.toFixed(2) : '-') +
                   '  Y ' + (isFinite(syv) ? syv.toFixed(2) : '-'));
      }
    }
    zeroLine.style.display = '';
    zeroLine.textContent = lines.join('\n');
  }

  function resetBoardPoints(){
    zeroPos = null;
    hEndPos = null;
    cornerPos = null;
    alignTarget = 'first';
    renderZeroLine();
    updateAlignLabels();
  }

  // 由 1# / 横向最后 / 矩阵最后 三个触点反算小板步距（行/列 >1 才需要对应点）
  function applyStepFromPoints(){
    if(!boardInfo || !zeroPos) return '';
    const b = boardInfo;
    const parts = [];
    const warns = [];

    if(b.cols > 1 && hEndPos){
      const sx = (hEndPos.x - zeroPos.x) / (b.cols - 1);
      if(!(sx > 0)) warns.push('横向最后触点 X 需大于 1# 触点 X');
      else { if(stepXEl) stepXEl.value = sx.toFixed(2); parts.push('X ' + sx.toFixed(2)); }
    }
    if(b.rows > 1 && cornerPos){
      const sy = (cornerPos.y - zeroPos.y) / (b.rows - 1);
      if(!(sy > 0)) warns.push('矩阵最后触点 Y 需大于 1# 触点 Y');
      else { if(stepYEl) stepYEl.value = sy.toFixed(2); parts.push('Y ' + sy.toFixed(2)); }
    }

    // 三点一致性检查（允许 1.5mm 偏差）
    if(hEndPos && b.cols > 1 && Math.abs(hEndPos.y - zeroPos.y) > 1.5){
      warns.push('横向最后触点 Y 与 1# 偏差 ' + Math.abs(hEndPos.y - zeroPos.y).toFixed(1) + ' mm');
    }
    if(cornerPos && b.rows > 1 && hEndPos && b.cols > 1 &&
       Math.abs(cornerPos.x - hEndPos.x) > 1.5){
      warns.push('矩阵最后触点 X 与横向最后偏差 ' + Math.abs(cornerPos.x - hEndPos.x).toFixed(1) + ' mm');
    }

    let msg = parts.length ? ('已算出小板步距 ' + parts.join('  ')) : '';
    if(warns.length) msg += (msg ? '；' : '') + '注意：' + warns.join('；');
    return msg;
  }

  /* ---- 步骤提示（累加，不覆盖上一条）---- */
  let alignRows = [];

  function resetAlignSteps(){
    const box = document.getElementById('alignSteps');
    if(box) box.innerHTML = '';
    alignRows = [];
  }

  function addAlignStep(text){
    const box = document.getElementById('alignSteps');
    if(!box) return null;
    const row = document.createElement('div');
    row.className = 'align-step';
    const dot = document.createElement('span');
    dot.className = 'dot';
    const txt = document.createElement('span');
    txt.textContent = text;
    row.appendChild(dot);
    row.appendChild(txt);
    box.appendChild(row);
    alignRows.push(row);
    return row;
  }

  function finishAlignStep(i){
    if(alignRows[i]) alignRows[i].classList.add('done');
  }

  function setAlignRowText(row, text){
    if(row && row.lastChild) row.lastChild.textContent = text;
  }

  function setMoveHint(t){ if(moveHint) moveHint.textContent = t; }

  function fmtPos(){
    return 'X ' + pos.x.toFixed(1) +
           '  ·  Y ' + pos.y.toFixed(1) +
           '  ·  Z ' + pos.z.toFixed(1);
  }

  function syncPosInputs(){
    if(posX) posX.value = pos.x.toFixed(1);
    if(posY) posY.value = pos.y.toFixed(1);
    if(posZ) posZ.value = pos.z.toFixed(1);
    updatePressBtn();
  }

  // 下压仅在“当前 Z = 零触点 Z”时可用
  function updatePressBtn(){
    if(!btnPress) return;
    const ref = curRef();
    const ready = !!ref && Math.abs(pos.z - ref.z) < 0.05;
    btnPress.disabled = !ready;
    btnPress.title = ready ? '' : '需先回到触点高度';
  }

  const CHIP_LABELS = {
    chip:'芯片', dev:'Device ID', flash:'Flash', uid:'UID',
    flashable:'可烧录', rev:'版本', mac:'MAC', id:'ID',
    sec:'安全信息', boot:'SecureBoot', enc:'Flash 加密',
    dl:'安全下载', jtag:'JTAG', lock:'锁定', err:'错误'
  };

  async function sendGcode(gcode){
    const r = await fetch('/api/move', {
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({gcode: gcode})
    });
    return await r.json();
  }

  btnAlign.addEventListener('click', function(){
    if(scanning) return;                        // 批量读取中
    if(!selectedDev){ openStart(); return; }   // 还没选烧录器：先选
    // 归零/移到起点/装探针已归到第 2 步打印机流程：没做过就先补做
    if(!preAlignDone){ startPrnSeq(); return; }
    openAlignTarget(nextPendingTarget() || 'first');
  });

  document.getElementById('btnAlignClose').addEventListener('click', closeAlign);
  maskAlign.addEventListener('mousedown', function(e){
    if(e.target === maskAlign) closeAlign();
  });

  // 第一步：打印机坐标归零
  document.getElementById('btnHome').addEventListener('click', async function(){
    showPrnStep(2);
    alignPhase = 1;
    resetAlignSteps();
    const row = addAlignStep('归零中，停止运动后请点击确定');

    try{
      const r = await fetch('/api/home', {method:'POST'});
      const j = await r.json();
      if(!j.ok){
        setAlignRowText(row, '归零指令发送失败：' + (j.error || '未知错误'));
      }
    }catch(err){
      setAlignRowText(row, '请求失败：' + err);
    }
  });

  // 跳过归零：直接进入移动步骤（打印机已归零过时使用）
  document.getElementById('btnSkipHome').addEventListener('click', function(){
    showPrnStep(2);
    alignPhase = 1;
    resetAlignSteps();
    addAlignStep('已跳过归零，停止运动后请点击确定');
  });

  // 第二步：确认归零 -> 移动到起点；再确认 -> 手动微调
  document.getElementById('btnHomeOk').addEventListener('click', async function(){
    if(alignPhase === 1){
      alignPhase = 2;
      finishAlignStep(0);

      pos = { x: START_X, y: START_Y, z: SAFE_Z };
      const row = addAlignStep('正在向 X ' + START_X + ' Y ' + START_Y +
                               ' Z ' + SAFE_Z + ' 移动');
      try{
        // 先抬 Z 再动 XY，避免拖刷（速度已加倍）
        const j = await sendGcode('G90\nG1 Z' + SAFE_Z + ' F1200\n' +
                                  'G1 X' + START_X + ' Y' + START_Y + ' F12000');
        if(!j.ok){
          setAlignRowText(row, '移动指令发送失败：' + (j.error || '未知错误'));
        }
      }catch(err){
        setAlignRowText(row, '请求失败：' + err);
      }
      return;
    }

    // alignPhase === 2：进入「安装烧录器」步骤（烧录器/固件已在步骤 0 选好）
    finishAlignStep(1);
    syncPosInputs();
    showPrnStep(3);
  });

  // 步骤 0：读取 MQTT 设备
  // 自动轮询：电脑端后启动/重启时设备可能还没重连，持续找到出现为止（最长 45 秒）；
  // 找到唯一设备就自动选中。
  let devPollTok = 0;

  async function readDevices(){
    const tok = ++devPollTok;
    const t0  = Date.now();
    const MAX_MS = 45000;
    btnMount.disabled = true;
    devList.style.display = '';
    let lastJ = null;

    while(tok === devPollTok){
      if(!maskStart.classList.contains('show')){      // 弹窗已关：停止轮询
        btnMount.disabled = false;
        btnMount.textContent = '重新读取设备';
        return;
      }
      const sec = Math.round((Date.now() - t0) / 1000);
      btnMount.textContent = '正在寻找设备… ' + sec + ' s';
      devList.innerHTML = '<div class="dev-empty">正在寻找设备… ' + sec + ' s' +
        '<div class="dev-hint">设备连上 MQTT 后会自动出现（最长等 45 秒）</div></div>';

      let j;
      try{
        const r = await fetch('/api/mqtt/devices');
        j = await r.json();
      }catch(err){
        j = {ok:false, error:String(err)};
      }
      if(tok !== devPollTok) return;          // 已被新一轮读取取代
      lastJ = j;

      if(j.ok && j.devices && j.devices.length){
        devList.innerHTML = j.devices.map(function(d){
          const id  = String(d.id || '?');
          const ver = d.ver ? String(d.ver) : '未获取到版本';
          return '<div class="dev-item" data-id="' + id + '">' +
                 '<span class="dev-id">' + id + '</span>' +
                 '<span class="dev-ver">' + ver + '</span></div>';
        }).join('');
        btnMount.disabled = false;
        btnMount.textContent = '重新读取设备';
        if(j.devices.length === 1 && !selectedDev){
          const only = devList.querySelector('.dev-item');
          if(only) only.click();
        }
        return;
      }
      if(Date.now() - t0 > MAX_MS) break;
      await sleep(1000);
    }
    if(tok !== devPollTok) return;

    const q = (lastJ && lastJ.mqtt) || {};
    let hint;
    if(lastJ && !lastJ.ok){
      hint = '读取失败：' + (lastJ.error || '未知错误');
    }else if(q.connected){
      hint = '电脑端已连 broker ' + (q.host || '?') + ':' + (q.port || '?') +
             '，但设备没有回应。请检查：设备已联网；设备端「设置→MQTT」填的是同一服务器，并停在该页面；' +
             '设备连上后再点上面按钮重新读取。';
    }else{
      hint = '电脑端 MQTT 未连接' + (q.error ? '（' + q.error + '）' : '') +
             '，目标 ' + (q.host || '未配置') + ':' + (q.port || '?');
    }
    devList.innerHTML =
      '<div class="dev-empty">未发现设备，请确认烧录器已上电并连上 MQTT' +
      '<div class="dev-hint">' + hint + '</div></div>';
    btnMount.disabled = false;
    btnMount.textContent = '重新读取设备';
  }

  btnMount.addEventListener('click', readDevices);

  // 弹窗打开时自动读取（页面刚打开、或重新打开且还没选设备）
  function autoReadDevices(){
    if(!selectedDev && maskStart.classList.contains('show')) readDevices();
  }
  document.getElementById('btnStart').addEventListener('click', function(){
    setTimeout(autoReadDevices, 0);
  });
  setTimeout(autoReadDevices, 0);              // 页面首次打开

  // ---- 选中设备 ----
  devList.addEventListener('click', function(e){
    const item = e.target.closest('.dev-item');
    if(!item) return;
    devList.querySelectorAll('.dev-item').forEach(function(x){
      x.classList.toggle('sel', x === item);
    });
    selectedDev = item.dataset.id;
    selectedFw = null;
    storedJob = null;
    if(jobInfoEl){ jobInfoEl.style.display = 'none'; jobInfoEl.innerHTML = ''; }
    btnFwNext.style.display = 'none';
    fwRom = '';
    fwAll = 0;
    fwItems = [];
    document.querySelectorAll('.rom-btn').forEach(function(b){
      b.classList.remove('active');
    });
    fwList.style.display = 'none';
    fwList.innerHTML = '';
    romSec.style.display = '';
  });

  // ---- 固件类型 ----
  function fwApi(cname, start){
    return fetch('/api/mqtt/request', {
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({
        id: selectedDev,
        cmd: {C: cname, start: String(start)},
        expect: cname,
        timeout: 8
      })
    }).then(function(r){ return r.json(); });
  }

  function renderFw(){
    if(!fwItems.length){
      fwList.innerHTML = '<div class="dev-empty">设备上没有固件</div>';
      return;
    }
    let html = fwItems.map(function(it){
      const sel = (selectedFw === it.id) ? ' sel' : '';
      return '<div class="fw-item' + sel + '" data-fw="' + it.id + '">' +
             '<span class="fw-id">' + it.id + '</span>' +
             '<span class="fw-name">' + it.name + '</span></div>';
    }).join('');
    if(fwItems.length < fwAll){
      html += '<button class="fw-more" id="fwMore">加载更多（' +
              fwItems.length + ' / ' + fwAll + '）</button>';
    }
    fwList.innerHTML = html;
    const more = document.getElementById('fwMore');
    if(more) more.addEventListener('click', function(){ loadFw(fwRom, fwItems.length + 1); });
  }

  async function loadFw(rom, start){
    const cname = (rom === 'arm') ? 'arm-list' : 'esp-list';
    fwRom = rom;
    if(start === 1){
      fwItems = [];
      fwAll = 0;
    }
    fwList.style.display = '';
    fwList.innerHTML = '<div class="dev-empty">正在读取固件列表…</div>';

    try{
      const j = await fwApi(cname, start);
      if(!j.ok){
        fwList.innerHTML = '<div class="dev-empty">读取失败：' +
          (j.error || '未知错误') + '</div>';
        return;
      }
      const resp = j.response || {};
      fwAll = parseInt(resp['all-num'] || '0', 10) || 0;
      const arr = Array.isArray(resp.list) ? resp.list : [];
      for(let i = 0; i + 1 < arr.length; i += 2){
        fwItems.push({ id: arr[i], name: String(arr[i + 1]) });
      }
      renderFw();
    }catch(err){
      fwList.innerHTML = '<div class="dev-empty">请求失败：' + err + '</div>';
    }
  }

  document.querySelectorAll('.rom-btn').forEach(function(btn){
    btn.addEventListener('click', function(){
      if(!selectedDev) return;
      const rom = btn.dataset.rom;
      fwRom = rom;
      selectedFw = null;
      storedJob = null;
      if(jobInfoEl){ jobInfoEl.style.display = 'none'; jobInfoEl.innerHTML = ''; }
      btnFwNext.style.display = 'none';
      document.querySelectorAll('.rom-btn').forEach(function(b){
        b.classList.toggle('active', b === btn);
      });

      if(rom === 'stm8'){
        fwList.style.display = '';
        fwList.innerHTML = '<div class="dev-empty">设备端暂未实现 STM8 固件列表</div>';
        return;
      }
      loadFw(rom, 1);
    });
  });

  // ---- 选中固件 ----
  fwList.addEventListener('click', function(e){
    const item = e.target.closest('.fw-item');
    if(!item) return;
    selectedFw = item.dataset.fw;
    fwList.querySelectorAll('.fw-item').forEach(function(x){
      x.classList.toggle('sel', x === item);
    });
    btnFwNext.style.display = '';
    loadStoredJob();
  });

  // ---- 读出该固件已存储的设置（.job：零触点/压紧/抬升/步距/板阵），作为后续默认值 ----
  async function loadStoredJob(){
    storedJob = null;
    const tok = selectedFw;
    let fwItem = null;
    for(let i = 0; i < fwItems.length; i++){
      if(String(fwItems[i].id) === String(tok)){ fwItem = fwItems[i]; break; }
    }
    if(!fwItem || !jobInfoEl) return;

    jobInfoEl.className = 'job-info none';
    jobInfoEl.style.display = '';
    jobInfoEl.textContent = '正在读取存储的设置…';

    let resp = null;
    try{
      // 服务端读设备上的 .job，并用其中的打印机信息自动连接打印机（访问码不经过浏览器）
      const j = await fetch('/api/job/load', {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body: JSON.stringify({id: selectedDev, name: fwItem.name, rom: fwRom})
      }).then(function(r){ return r.json(); });
      if(j.ok) resp = j;
      else if(tok === selectedFw){
        jobInfoEl.textContent = '读取存储设置失败：' + (j.error || '未知错误') + '（将手动设置）';
        return;
      }
    }catch(err){
      if(tok === selectedFw) jobInfoEl.textContent = '读取存储设置失败：' + err + '（将手动设置）';
      return;
    }
    if(tok !== selectedFw) return;          // 期间用户已改选

    if(!resp || !resp.found ||
       !Array.isArray(resp.zero) || resp.zero.length < 3){
      jobInfoEl.textContent = '该固件还没有存储设置（需手动设置打印机和目标板）';
      return;
    }

    const num = function(v){ const n = parseFloat(v); return isFinite(n) ? n : null; };
    const st = Array.isArray(resp.step) ? resp.step : [];
    storedJob = {
      zero:  { x: num(resp.zero[0]), y: num(resp.zero[1]), z: num(resp.zero[2]) },
      press: num(resp.press),
      lift:  num(resp.lift),
      step:  { x: num(st[0]), y: num(st[1]) },
      cols:  parseInt(resp.cols, 10) || 0,
      rows:  parseInt(resp.rows, 10) || 0,
      printer: resp.printer || null        // {host, sn, connected, error}；无访问码
    };
    const z = storedJob.zero;
    if(z.x === null || z.y === null || z.z === null){ storedJob = null; }

    if(!storedJob){
      jobInfoEl.textContent = '该固件存储的设置无效（需手动设置）';
      return;
    }
    const f1 = function(v){ return (v === null) ? '-' : v.toFixed(1); };
    const pr = storedJob.printer;
    let prTxt;
    if(!pr) prTxt = '打印机：任务里没有打印机信息，需手动配置';
    else if(pr.connected) prTxt = '打印机 ' + pr.host + ' 已连接';
    else prTxt = '打印机 ' + pr.host + ' 未连上：' + (pr.error || '') + '，需手动配置';
    jobInfoEl.className = 'job-info';
    jobInfoEl.innerHTML =
      '已读取存储的设置，将作为默认值：<br>' + prTxt + '<br>' +
      '零触点 X ' + f1(z.x) + '  Y ' + f1(z.y) + '  Z ' + f1(z.z) + '<br>' +
      '压紧 ' + f1(storedJob.press) + ' mm · 抬升 ' + f1(storedJob.lift) + ' mm' +
      ((storedJob.step.x > 0 || storedJob.step.y > 0)
        ? (' · 步距 ' + f1(storedJob.step.x) + ' / ' + f1(storedJob.step.y) + ' mm') : '') +
      (storedJob.cols ? (' · 板阵 ' + storedJob.cols + '×' + storedJob.rows) : '');
  }

  // ---- 下一步：用存储的设置自动建好目标板 / 板间距，跳过打印机与目标板手动输入 ----
  btnFwNext.addEventListener('click', async function(){
    if(!selectedFw) return;
    const sj = storedJob;
    flowSt.s1 = true;
    refreshFlow();
    closeStart();
    if(!sj) return;                        // 没有存储设置：走手动流程

    if(sj.printer && sj.printer.connected) showMainMenu();

    if(sj.press > 0) heights.p = sj.press;
    if(sj.step.x > 0) gaps.h = sj.step.x;
    if(sj.step.y > 0) gaps.v = sj.step.y;

    if(sj.cols >= 1 && sj.rows >= 1){
      try{
        const r = await fetch('/api/board', {
          method:'POST',
          headers:{'Content-Type':'application/json'},
          body: JSON.stringify({
            cols: sj.cols, rows: sj.rows,
            height: heights.h, press_height: heights.p
          })
        });
        const j = await r.json();
        if(j.ok) renderBoard(j.board);
      }catch(err){ /* 失败则回到手动：点「创建目标板」 */ }
    }

    // 打印机没连上：弹出配置窗口手动填写
    if(!(sj.printer && sj.printer.connected)) btnCfgPrinter.click();
  });

  // ---- 步骤 3：已捆绑好 → 进入移动控制（步骤 4），用存储的设置填默认值 ----
  btnMountDone.addEventListener('click', function(){
    syncPosInputs();
    // 步距默认：存储值 > 已录入的板间距（步距 = 板宽 + 间距），用户可改
    const sj = storedJob;
    const hasStep = !!sj && sj.step.x > 0 && sj.step.y > 0;
    if(stepXEl) stepXEl.value = hasStep ? sj.step.x.toFixed(2)
                                        : ((gaps.h !== null) ? gaps.h.toFixed(1) : '');
    if(stepYEl) stepYEl.value = hasStep ? sj.step.y.toFixed(2)
                                        : ((gaps.v !== null) ? gaps.v.toFixed(1) : '');
    if(pressHEl) pressHEl.value = (sj && sj.press > 0) ? sj.press.toFixed(1) : heights.p.toFixed(1);
    if(liftZEl && sj && sj.lift > 0) liftZEl.value = sj.lift.toFixed(1);
    updatePressBtn();

    resetBoardPoints();
    let hint = '请移动到 #1 号板的刷机触点上';
    if(sj){
      // 1# 板位触点 = 存储的零触点；N# 对角板位 = 零触点 + (列数-1 / 行数-1) × 步距（与写 .job 时同一公式）
      const r1 = function(v){ return Math.round(v * 10) / 10; };
      zeroPos = { x: sj.zero.x, y: sj.zero.y, z: sj.zero.z };
      boardIdx = 0;
      let cornerTxt = '';
      const bc = boardInfo ? boardInfo.cols : 0;
      const br = boardInfo ? boardInfo.rows : 0;
      if(hasStep && boardInfo && sj.cols === bc && sj.rows === br && bc * br > 1){
        cornerPos = { x: r1(sj.zero.x + (bc - 1) * sj.step.x),
                      y: r1(sj.zero.y + (br - 1) * sj.step.y),
                      z: sj.zero.z };
        cornerTxt = '；' + cornerNo() + '#板位 X ' + cornerPos.x.toFixed(1) +
                    ' Y ' + cornerPos.y.toFixed(1) + ' Z ' + cornerPos.z.toFixed(1);
      }
      renderZeroLine();
      updateAlignLabels();
      // 零触点填进坐标框：点「确定」会先抬 Z 再安全移过去，微调后再点「确定已对准触点」
      if(posX) posX.value = sj.zero.x.toFixed(1);
      if(posY) posY.value = sj.zero.y.toFixed(1);
      if(posZ) posZ.value = sj.zero.z.toFixed(1);
      hint = '已按存储设置载入 1#板位 X ' + sj.zero.x.toFixed(1) + ' Y ' + sj.zero.y.toFixed(1) +
             ' Z ' + sj.zero.z.toFixed(1) + cornerTxt +
             '：点「1#板位」/「' + cornerNo() + '#板位」移动过去，微调后点「确定已对准触点」更新';
      if(boardInfo && sj.cols && (sj.cols !== boardInfo.cols || sj.rows !== boardInfo.rows)){
        hint += '。注意：存储的板阵 ' + sj.cols + '×' + sj.rows +
                ' 与当前目标板 ' + boardInfo.cols + '×' + boardInfo.rows + ' 不一致，未载入对角板位';
      }
    }
    setMoveHint(hint);
    if(chipInfo){
      chipInfo.style.display = 'none';
      chipInfo.innerHTML = '';
    }
    updatePressBtn();

    // 归零 → 移到起点 → 装好探针 已完成：结束第 2 步，进入第 3 步「小板对位」
    preAlignDone = true;
    showPrnStep(0);
    maskPrinter.classList.remove('show');
    refreshFlow();
    if(boardInfo){
      const pending = nextPendingTarget();
      if(pending) openAlignTarget(pending);
    }
  });

  // ---- 手动输入绝对坐标 ----
  btnPosGo.addEventListener('click', async function(){
    const nx = parseFloat(posX.value);
    const ny = yLocked ? pos.y : parseFloat(posY.value);   // 锁定 Y 时忽略 Y 输入
    const nz = parseFloat(posZ.value);

    if(!isFinite(nx) || !isFinite(ny) || !isFinite(nz)){
      setMoveHint('请输入数字');
      return;
    }
    if(nx < 0 || nx > 256 || ny < 0 || ny > 256 || nz < 0 || nz > 256){
      setMoveHint('超出范围（0 ~ 256 mm）');
      return;
    }

    const xyMoved = (nx !== pos.x) || (ny !== pos.y);
    if(!xyMoved && nz === pos.z){
      setMoveHint('位置未变化');
      return;
    }

    // 有 XY 移动时：先抬 Z 50mm，再平移，最后降到目标 Z，避免撞件
    const cmds = ['G90'];
    if(xyMoved){
      const liftZ = Math.min(256, Math.max(pos.z, nz) + liftH());
      cmds.push('G1 Z' + liftZ + ' F1200');
      cmds.push('G1 X' + nx + ' Y' + ny + ' F12000');
      cmds.push('G1 Z' + nz + ' F1200');
    }else{
      cmds.push('G1 Z' + nz + ' F1200');
    }

    btnPosGo.disabled = true;
    setMoveHint('移动中…');
    try{
      const j = await sendGcode(cmds.join('\n'));
      if(!j.ok){
        setMoveHint('移动失败：' + (j.error || '未知错误'));
      }else{
        pos.x = nx; pos.y = ny; pos.z = nz;
        syncPosInputs();
        setMoveHint(alignMoveHint());
      }
    }catch(err){
      setMoveHint('请求失败：' + err);
    }finally{
      setTimeout(function(){ btnPosGo.disabled = false; }, 600);
    }
  });

  // ---- 记录当前对位目标的触点位置（只记录，不做步距校验） ----
  function recordAlignPoint(){
    if(!boardInfo){ setMoveHint('请先创建目标板'); return false; }
    const p = { x: pos.x, y: pos.y, z: pos.z };

    if(alignTarget === 'hlast'){
      if(!zeroPos){ setMoveHint('请先对位 1# 小板'); return false; }
      hEndPos = p;
    }else if(alignTarget === 'tlast'){
      if(!zeroPos){ setMoveHint('请先对位 1# 小板'); return false; }
      if(boardInfo.cols > 1 && !hEndPos){ setMoveHint('请先对位横向最后一块小板'); return false; }
      cornerPos = p;
    }else{
      zeroPos = p;
      boardIdx = 0;
    }

    const extra = applyStepFromPoints();
    setMoveHint(targetLabel(alignTarget) + '#小板位触点已记录' +
                (extra ? '。' + extra : '') +
                (alignReady() ? '。全部触点位置已算出。' : '。请对位下一个小板。'));
    renderZeroLine();
    updatePressBtn();
    updateAlignBtn();
    return true;
  }

  // ---- 确定：记录当前触点，然后回到板阵页（下一块小板的按钮会点亮） ----
  btnZero.addEventListener('click', function(){
    if(recordAlignPoint()){
      setTimeout(function(){
        maskAlign.classList.remove('show');
        setYLock(false);
      }, 350);
    }
  });

  // ---- 通用安全移动：先抬 Z -> 平移 -> 降到目标 Z（返回 true = 已到位 / 已在目标；false = 失败）----
  async function goToSafe(tx, ty, tz, okText, btn){
    const xyMoved = (tx !== pos.x) || (ty !== pos.y);
    const cmds = ['G90'];

    if(xyMoved){
      const liftZ = Math.min(256, Math.max(pos.z, tz) + liftH());
      cmds.push('G1 Z' + liftZ + ' F1200');
      cmds.push('G1 X' + tx + ' Y' + ty + ' F12000');
      cmds.push('G1 Z' + tz + ' F1200');
    }else if(tz !== pos.z){
      cmds.push('G1 Z' + tz + ' F1200');
    }else{
      setMoveHint('已在目标位置');
      return true;
    }

    btn.disabled = true;
    setMoveHint('移动中…');
    let ok = false;
    try{
      const j = await sendGcode(cmds.join('\n'));
      if(!j.ok){
        setMoveHint('移动失败：' + (j.error || '未知错误'));
      }else{
        pos = { x: tx, y: ty, z: tz };
        syncPosInputs();
        setMoveHint(okText);
        ok = true;
      }
    }catch(err){
      setMoveHint('请求失败：' + err);
    }finally{
      setTimeout(function(){ btn.disabled = false; }, 800);
    }
    return ok;
  }

  // ---- 对位完成后：抬 Z -> 前往记录的触点位置 ----
  function setGoStatus(t){
    const el = document.getElementById('goStatus');
    if(el) el.textContent = t || '';
  }

  async function goToAligned(t, btn){
    if(scanning || traversing){ setGoStatus('批量操作进行中，请稍候…'); return; }
    const pt = (t === 'hlast') ? hEndPos : (t === 'tlast' ? cornerPos : zeroPos);
    if(!pt){ setGoStatus('该小板还没有对位记录'); return; }
    const label = targetLabel(t) + '#小板';
    setGoStatus('正在前往 ' + label + '…');
    const ok = await goToSafe(pt.x, pt.y, pt.z,
      '已到达 ' + label + ' X ' + pt.x.toFixed(1) + '  Y ' + pt.y.toFixed(1) + '  Z ' + pt.z.toFixed(1),
      btn);
    setGoStatus(ok
      ? ('已到达 ' + label + '：X ' + pt.x.toFixed(1) + '  Y ' + pt.y.toFixed(1) + '  Z ' + pt.z.toFixed(1))
      : '移动失败（请检查打印机是否已连接）');
  }

  // ---- 遍历所有小板（蛇形，每点下压停留 1 秒；再点一次可停止）----
  async function traverseAllBoards(btn){
    if(traversing){
      traverseStop = true;
      setGoStatus('正在停止…');
      return;
    }
    if(scanning){ setGoStatus('读取/烧录进行中，请稍候…'); return; }
    if(!boardInfo){ setGoStatus('请先创建目标板'); return; }
    if(!alignReady()){ setGoStatus('请先完成 3 个触点对位'); return; }

    const sx = (boardInfo.cols > 1) ? parseFloat(stepXEl.value) : 0;
    const sy = (boardInfo.rows > 1) ? parseFloat(stepYEl.value) : 0;
    if((boardInfo.cols > 1 && !(sx > 0)) || (boardInfo.rows > 1 && !(sy > 0))){
      setGoStatus('步距无效，请重新对位');
      return;
    }
    const press = parseFloat(pressHEl.value);
    if(!isFinite(press) || press <= 0){ setGoStatus('压紧高度无效'); return; }
    const pressZ = zeroPos.z - press;
    if(pressZ < 0){ setGoStatus('下压后 Z 小于 0（' + pressZ.toFixed(1) + '）'); return; }

    const pts = boardPoints(sx, sy);
    for(let i = 0; i < pts.length; i++){
      if(pts[i].x < 0 || pts[i].x > 256 || pts[i].y < 0 || pts[i].y > 256){
        setGoStatus('第 ' + (i + 1) + ' 点超出范围：X ' +
                    pts[i].x.toFixed(1) + ' Y ' + pts[i].y.toFixed(1));
        return;
      }
    }

    traversing = true;
    traverseStop = false;
    btn.textContent = '停止遍历';
    btn.classList.add('go-stop');
    ['btnGo1','btnGoH','btnGoT'].forEach(function(id){
      const el = document.getElementById(id);
      if(el) el.disabled = true;
    });

    let done = 0;
    for(let i = 0; i < pts.length; i++){
      if(traverseStop) break;

      const p = pts[i];
      const startZ = pos.z;
      const startX = pos.x;
      const startY = pos.y;
      const liftZ = Math.min(256, Math.max(startZ, zeroPos.z) + liftH());

      const gcode = 'G90\n' +
                    'G1 Z' + liftZ + ' F1200\n' +
                    'G1 X' + p.x + ' Y' + p.y + ' F12000\n' +
                    'G1 Z' + zeroPos.z + ' F1200\n' +
                    'G1 Z' + pressZ + ' F600';

      // 估算到位时间：Z 20mm/s、XY 200mm/s、下压 10mm/s，再乘 1.4 的加减速余量
      const zSpd  = 1200 / 60;
      const xySpd = 12000 / 60;
      const dist  = Math.hypot(p.x - startX, p.y - startY);
      const moveSec = Math.abs(liftZ - startZ) / zSpd +
                      dist / xySpd +
                      Math.abs(zeroPos.z - liftZ) / zSpd +
                      press / 10;
      const waitMs = Math.round(moveSec * 1000 * 1.4) + 300 + 1000;

      setGoStatus('遍历中 ' + (i + 1) + ' / ' + pts.length +
                  '   X ' + p.x.toFixed(1) + '  Y ' + p.y.toFixed(1));

      try{
        const j = await sendGcode(gcode);
        if(!j.ok){
          setGoStatus('第 ' + (i + 1) + ' 点发送失败：' + (j.error || '未知错误'));
          break;
        }
        pos = { x: p.x, y: p.y, z: pressZ };
        boardIdx = i;
        syncPosInputs();
        done++;
      }catch(err){
        setGoStatus('请求失败：' + err);
        break;
      }

      await sleep(waitMs);
    }

    // 收尾：抬回触点高度，不再压着板子
    if(pos.z < zeroPos.z){
      try{
        const j = await sendGcode('G90\nG1 Z' + zeroPos.z + ' F600');
        if(j.ok){ pos.z = zeroPos.z; syncPosInputs(); }
      }catch(err){ /* 忽略 */ }
    }

    traversing = false;
    btn.textContent = '遍历所有小板';
    btn.classList.remove('go-stop');
    ['btnGo1','btnGoH','btnGoT'].forEach(function(id){
      const el = document.getElementById(id);
      if(el) el.disabled = false;
    });
    setGoStatus((traverseStop ? '已停止' : '遍历完成') +
                '，共完成 ' + done + ' / ' + pts.length + ' 块小板');
  }

  // ---- 板阵页：读取所有小板的芯片信息（进度显示在底部状态栏，不弹对位窗口）----
  async function readAllChips(btn){
    if(scanning || traversing){ setGoStatus('批量操作进行中，请稍候…'); return; }
    if(!alignReady()){ setGoStatus('请先完成 3 个触点对位'); return; }
    btn.disabled = true;
    try{
      await runBatch(false, true);
    }finally{
      btn.disabled = false;
    }
  }

  // ---- 板阵页：对位完成 → 写入任务并解锁自动烧录 ----
  async function finishAlign(btn){
    if(scanning || traversing){ setGoStatus('批量操作进行中，请稍候…'); return; }
    if(!alignReady()){ setGoStatus('请先完成 3 个触点对位'); return; }
    btn.disabled = true;
    setGoStatus('正在写入任务…');
    const r = await pushJobNow();
    btn.disabled = false;
    if(r.ok){
      flowSt.s4 = true;
      refreshFlow();
      setGoStatus(r.msg.replace(/\n/g, ' ') + '（已解锁自动烧录/存储）');
    }else{
      setGoStatus(r.msg);
    }
  }

  // ---- 蛇形逐行生成所有小板的第 1 个触点位置（遍历 / 下一小板 共用）----
  function boardPoints(sx, sy){
    const pts = [];
    for(let r = 0; r < boardInfo.rows; r++){
      for(let c = 0; c < boardInfo.cols; c++){
        const col = (r % 2 === 0) ? c : (boardInfo.cols - 1 - c);
        pts.push({ x: zeroPos.x + col * sx, y: zeroPos.y + r * sy });
      }
    }
    return pts;
  }

  // ---- 下压 ----
  btnPress.addEventListener('click', async function(){
    const ref = curRef();
    if(!ref){
      setMoveHint('请先点击「确定已对准触点」记录触点');
      return;
    }
    const p = parseFloat(pressHEl.value);
    if(!isFinite(p) || p <= 0){
      setMoveHint('压紧高度无效');
      return;
    }
    const target = ref.z - p;
    if(target < 0){
      setMoveHint('下压后 Z 小于 0（' + target.toFixed(1) + '）');
      return;
    }

    btnPress.disabled = true;
    setMoveHint('下压中…');
    try{
      const j = await sendGcode('G90\nG1 Z' + target + ' F600');
      if(!j.ok){
        setMoveHint('下压失败：' + (j.error || '未知错误'));
      }else{
        pos.z = target;
        syncPosInputs();
        setMoveHint('已下压到 Z ' + target.toFixed(1) +
                    '（压紧 ' + p.toFixed(1) + ' mm）');
      }
    }catch(err){
      setMoveHint('请求失败：' + err);
    }finally{
      updatePressBtn();
    }
  });

  // ---- N# 对角板位：已记录过则回到记录点微调；否则按 1# + 步距估算位置 ----
  btnCorner.addEventListener('click', function(){
    if(!boardInfo){ setMoveHint('请先创建目标板'); return; }
    if(!zeroPos){ setMoveHint('请先确定 1#板位触点'); return; }

    let tx, ty, tz;
    if(cornerPos){
      tx = cornerPos.x; ty = cornerPos.y; tz = cornerPos.z;
    }else{
      const sx = parseFloat(stepXEl.value);
      const sy = parseFloat(stepYEl.value);
      if(!isFinite(sx) || !isFinite(sy) || sx <= 0 || sy <= 0){
        setMoveHint('请填写有效的小板步距（大于 0）');
        return;
      }
      tx = zeroPos.x + (boardInfo.cols - 1) * sx;
      ty = zeroPos.y + (boardInfo.rows - 1) * sy;
      tz = zeroPos.z;
    }

    if(tx < 0 || tx > 256 || ty < 0 || ty > 256){
      setMoveHint('对角板位超出范围：X ' + tx.toFixed(1) + '  Y ' + ty.toFixed(1));
      return;
    }

    selBoard = 'corner';
    updateAlignLabels();
    goToSafe(tx, ty, tz,
             '已到达' + cornerNo() + '#板位 X ' + tx.toFixed(1) + ' Y ' + ty.toFixed(1) +
             ' Z ' + tz.toFixed(1) + '，请微调后点「' + cornerNo() + '#板位 确定已对准触点」',
             btnCorner);
  });

  // ---- 1# 板位：切换到 1# 微调；已记录则回到记录点 ----
  btnBackZero.addEventListener('click', function(){
    selBoard = 'first';
    updateAlignLabels();
    if(!zeroPos){
      setMoveHint('请移动到 1#板位触点后，点「1#板位 确定已对准触点」');
      return;
    }

    goToSafe(zeroPos.x, zeroPos.y, zeroPos.z,
             '已到 1#板位 X ' + zeroPos.x.toFixed(1) +
             ' Y ' + zeroPos.y.toFixed(1) + ' Z ' + zeroPos.z.toFixed(1) +
             '，请微调后点「1#板位 确定已对准触点」',
             btnBackZero);
  });

  // ---- 遍历所有触点（蛇形逐行，每点停留 1 秒）----
  btnTraverse.addEventListener('click', async function(){
    if(traversing){
      traverseStop = true;
      setMoveHint('正在停止…');
      return;
    }

    if(!boardInfo){ setMoveHint('请先创建目标板'); return; }
    if(!zeroPos){ setMoveHint('请先点击「确定已对准触点」记录零触点'); return; }

    const sx = parseFloat(stepXEl.value);
    const sy = parseFloat(stepYEl.value);
    if(!isFinite(sx) || !isFinite(sy) || sx <= 0 || sy <= 0){
      setMoveHint('请填写有效的小板步距（大于 0）');
      return;
    }
    const press = parseFloat(pressHEl.value);
    if(!isFinite(press) || press <= 0){ setMoveHint('压紧高度无效'); return; }
    const pressZ = zeroPos.z - press;
    if(pressZ < 0){ setMoveHint('下压后 Z 小于 0（' + pressZ.toFixed(1) + '）'); return; }

    // 蛇形生成所有小板的第 1 个触点位置
    const pts = boardPoints(sx, sy);

    for(let i = 0; i < pts.length; i++){
      if(pts[i].x < 0 || pts[i].x > 256 || pts[i].y < 0 || pts[i].y > 256){
        setMoveHint('第 ' + (i + 1) + ' 点超出范围：X ' +
                    pts[i].x.toFixed(1) + ' Y ' + pts[i].y.toFixed(1));
        return;
      }
    }

    traversing = true;
    traverseStop = false;
    btnTraverse.textContent = '停止遍历';
    btnCorner.disabled = true;
    btnBackZero.disabled = true;
    btnZero.disabled = true;
    btnNextBoard.disabled = true;

    let done = 0;
    for(let i = 0; i < pts.length; i++){
      if(traverseStop) break;

      const p = pts[i];
      const startZ = pos.z;
      const startX = pos.x;
      const startY = pos.y;
      const liftZ = Math.min(256, Math.max(startZ, zeroPos.z) + liftH());

      const gcode = 'G90\n' +
                    'G1 Z' + liftZ + ' F1200\n' +
                    'G1 X' + p.x + ' Y' + p.y + ' F12000\n' +
                    'G1 Z' + zeroPos.z + ' F1200\n' +
                    'G1 Z' + pressZ + ' F600';

      // 估算到位时间：Z 20mm/s、XY 200mm/s、下压 10mm/s，再乘 1.4 的加减速余量
      const zSpd  = 1200 / 60;
      const xySpd = 12000 / 60;
      const dist  = Math.hypot(p.x - startX, p.y - startY);
      const moveSec = Math.abs(liftZ - startZ) / zSpd +
                      dist / xySpd +
                      Math.abs(zeroPos.z - liftZ) / zSpd +
                      press / 10;
      const waitMs = Math.round(moveSec * 1000 * 1.4) + 300 + 1000;

      setMoveHint('遍历中 ' + (i + 1) + ' / ' + pts.length +
                  '   X ' + p.x.toFixed(1) + '  Y ' + p.y.toFixed(1) +
                  '   下压 ' + press.toFixed(1) + ' mm，停留 1s');

      try{
        const j = await sendGcode(gcode);
        if(!j.ok){
          setMoveHint('第 ' + (i + 1) + ' 点发送失败：' + (j.error || '未知错误'));
          break;
        }
        pos = { x: p.x, y: p.y, z: pressZ };
        boardIdx = i;
        syncPosInputs();
        done++;
      }catch(err){
        setMoveHint('请求失败：' + err);
        break;
      }

      // 等运动完成（估算）+ 停留 1 秒
      await sleep(waitMs);
    }

    // 收尾：抬回零触点高度，不再压着板子
    if(pos.z < zeroPos.z){
      try{
        const j = await sendGcode('G90\nG1 Z' + zeroPos.z + ' F600');
        if(j.ok){
          pos.z = zeroPos.z;
          syncPosInputs();
          await sleep(Math.round(press / 10 * 1000 * 1.4) + 300);
        }
      }catch(err){ /* 忽略 */ }
    }

    traversing = false;
    btnTraverse.textContent = '遍历所有触点';
    btnCorner.disabled = false;
    btnBackZero.disabled = false;
    btnZero.disabled = false;
    btnNextBoard.disabled = false;

    setMoveHint(traverseStop
      ? ('已停止，完成 ' + done + ' / ' + pts.length + ' 个触点')
      : ('遍历完成，共 ' + done + ' 个触点'));
  });

  // ---- 下一小板：按蛇形顺序移动到下一块小板的触点 ----
  //   移动过程：先抬 Z（当前 Z / 零触点 Z 中较高者 + 抬升高度）→ 平移 XY → 降到零触点高度
  //   当前板号优先按“当前位置”匹配蛇形点位；匹配不上（手动事中挂离）则用上次记录的板号
  btnNextBoard.addEventListener('click', async function(){
    if(traversing) return;
    if(!boardInfo){ setMoveHint('请先创建目标板'); return; }
    if(!zeroPos){ setMoveHint('请先点击「确定已对准触点」记录零触点'); return; }

    const sx = parseFloat(stepXEl.value);
    const sy = parseFloat(stepYEl.value);
    if(boardInfo.cols > 1 && (!isFinite(sx) || sx <= 0) ||
       boardInfo.rows > 1 && (!isFinite(sy) || sy <= 0)){
      setMoveHint('请填写有效的小板步距（大于 0）');
      return;
    }
    const pts = boardPoints(isFinite(sx) ? sx : 0, isFinite(sy) ? sy : 0);

    let cur = -1;
    for(let i = 0; i < pts.length; i++){
      if(Math.abs(pts[i].x - pos.x) < 0.05 && Math.abs(pts[i].y - pos.y) < 0.05){ cur = i; break; }
    }
    if(cur < 0) cur = boardIdx;

    const next = cur + 1;
    if(next >= pts.length){
      setMoveHint('已是最后一块板（#' + pts.length + '）');
      return;
    }

    const p = pts[next];
    if(p.x < 0 || p.x > 256 || p.y < 0 || p.y > 256){
      setMoveHint('#' + (next + 1) + ' 号板超出范围：X ' + p.x.toFixed(1) + ' Y ' + p.y.toFixed(1));
      return;
    }

    const ok = await goToSafe(p.x, p.y, zeroPos.z,
      '已到 #' + (next + 1) + ' / ' + pts.length + ' 号板  X ' + p.x.toFixed(1) +
      ' Y ' + p.y.toFixed(1) + ' Z ' + zeroPos.z.toFixed(1) + '，可下压/获取芯片信息',
      btnNextBoard);
    if(ok) boardIdx = next;
  });

  // ---- 读取所有小板芯片信息 ----
  //   隐藏弹窗 → 从 #1 号板起（蛇形）：抬 Z → 平移 → 降到零触点高度 → 再下压「压紧高度」→ 读芯片信息
  //   读不到则每秒重试，最多 5 次；结果标在「目标板」对应小板上：✔ 读到 / ✘ 失败
  const btnScanAll  = document.getElementById('btnScanAll');
  const btnAutoFlash = document.getElementById('btnAuto');
  const scanBar     = document.getElementById('scanBar');
  const scanText    = document.getElementById('scanText');
  const btnScanStop = document.getElementById('btnScanStop');
  const SCAN_TRIES  = 5;
  let scanning  = false;
  let scanStop  = false;
  let scanResults = [];                 // [{idx,row,col,ok,tries,info|err}]
  let cellNav  = false;                 // 烧录完成后：点击小板即移过去
  let navBusy  = false;
  let navStep  = { sx: 0, sy: 0 };
  function boardCell(r, c){
    return document.querySelector('.board-cell[data-row="' + r + '"][data-col="' + c + '"]');
  }
  function setMark(r, c, kind, title){
    const cell = boardCell(r, c);
    if(!cell) return;
    let m = cell.querySelector('.cell-mark');
    if(!m){
      m = document.createElement('span');
      cell.appendChild(m);
    }
    m.className = 'cell-mark ' + kind;
    m.textContent = (kind === 'ok') ? '\u2714' : (kind === 'bad') ? '\u2718' : '\u2026';
    m.title = title || '';
  }
  function clearMarks(){
    document.querySelectorAll('.cell-mark').forEach(function(x){ x.remove(); });
  }
  function removeMark(r, c){
    const cell = boardCell(r, c);
    const m = cell && cell.querySelector('.cell-mark');
    if(m) m.remove();
  }

  // 发 G-code 并按估算时间等待到位（秒 × 1.4 加减速余量 + 0.5s 稳定）
  async function scanMove(lines, secs){
    const j = await sendGcode(['G90'].concat(lines).join('\n'));
    if(!j.ok) throw new Error(j.error || '发送失败');
    await sleep(Math.round(secs * 1000 * 1.4) + 500);
  }

  async function probeChip(){
    const cname = (fwRom === 'arm') ? 'arm-info' : 'esp-info';
    try{
      const j = await fetch('/api/mqtt/request', {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body: JSON.stringify({id: selectedDev, cmd: {C: cname}, expect: cname, timeout: 10})
      }).then(function(r){ return r.json(); });
      if(!j.ok) return { ok:false, err: j.error || '未知错误' };
      const resp = j.response || {};
      if(String(resp.ok) !== '1') return { ok:false, err: String(resp.err || '未检测到芯片') };
      return { ok:true, resp: resp };
    }catch(err){
      return { ok:false, err: String(err) };
    }
  }

  function infoTitle(resp){
    return Object.keys(resp).filter(function(k){ return k !== 'C' && k !== 'ok'; })
      .map(function(k){ return (CHIP_LABELS[k] || k) + ': ' + resp[k]; }).join('\n');
  }

  // 烧录当前固件到目标芯片（设备端阻塞执行，等到 done/fail）
  //   设备约每 5 秒上报一次进度（st=burn,pct）→ 轮询显示，并作为"仍在烧录"的心跳（服务端空闲超时 90s）
  async function flashFw(tag){
    const cname = fwRom + '-write';
    const t0 = Date.now();
    scanText.textContent = '烧录 ' + tag + '：烧录中…';
    const poll = setInterval(async function(){
      try{
        const p = await fetch('/api/mqtt/progress').then(function(r){ return r.json(); });
        const sec = Math.round((Date.now() - t0) / 1000);
        scanText.textContent = '烧录 ' + tag + '：' +
          (p.active ? ('进度 ' + p.pct + '%') : '烧录中') + '（已用 ' + sec + ' 秒）';
      }catch(e){ /* 忽略 */ }
    }, 1000);
    try{
      const j = await fetch('/api/mqtt/request', {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body: JSON.stringify({id: selectedDev,
          cmd: {C: cname, listID: String(selectedFw)}, expect: cname, timeout: 90})
      }).then(function(r){ return r.json(); });
      if(!j.ok) return { ok:false, err: j.error || '未知错误' };
      const resp = j.response || {};
      if(resp.st === 'done') return { ok:true, resp: resp };
      return { ok:false, err: String(resp.err || '烧录失败') };
    }catch(err){
      return { ok:false, err: String(err) };
    }finally{
      clearInterval(poll);
    }
  }

  btnScanStop.addEventListener('click', function(){
    if(scanning){
      scanStop = true;
      scanText.textContent = '正在停止…';
    }else{
      scanBar.classList.remove('show');
    }
  });

  async function runBatch(doFlash, fromBoard){
    if(scanning || traversing) return;
    const what = doFlash ? '烧录' : '读取芯片信息';
    function hint(t){ setMoveHint(t); if(fromBoard) setGoStatus(t); }
    if(!selectedDev || !selectedFw){ hint('请先在步骤 1 选择烧录器和固件'); return; }
    if(fwRom !== 'arm' && fwRom !== 'esp'){ hint('STM8 暂不支持' + what); return; }
    if(!boardInfo){ hint('请先创建目标板'); return; }
    if(!zeroPos){ hint('请先完成触点对位'); return; }

    const sx = (boardInfo.cols > 1) ? parseFloat(stepXEl.value) : 0;
    const sy = (boardInfo.rows > 1) ? parseFloat(stepYEl.value) : 0;
    if((boardInfo.cols > 1 && !(sx > 0)) || (boardInfo.rows > 1 && !(sy > 0))){
      hint('步距无效，请重新对位');
      return;
    }
    const press = parseFloat(pressHEl.value);
    if(!isFinite(press) || press <= 0){ hint('压紧高度无效'); return; }
    const pressZ = zeroPos.z - press;
    if(pressZ < 0){ hint('下压后 Z 小于 0（' + pressZ.toFixed(1) + '）'); return; }

    // 蛇形点位（带行列，用于在目标板上标记）
    const pts = [];
    for(let r = 0; r < boardInfo.rows; r++){
      for(let c = 0; c < boardInfo.cols; c++){
        const col = (r % 2 === 0) ? c : (boardInfo.cols - 1 - c);
        pts.push({ row: r, col: col,
                   x: zeroPos.x + col * (isFinite(sx) ? sx : 0),
                   y: zeroPos.y + r * (isFinite(sy) ? sy : 0) });
      }
    }
    for(let i = 0; i < pts.length; i++){
      if(pts[i].x < 0 || pts[i].x > 256 || pts[i].y < 0 || pts[i].y > 256){
        hint('第 ' + (i + 1) + ' 块板超出范围：X ' +
             pts[i].x.toFixed(1) + ' Y ' + pts[i].y.toFixed(1));
        return;
      }
    }

    // 开始：隐藏弹窗，显示进度条
    scanning = true;
    scanStop = false;
    scanResults = [];
    cellNav = false;
    navStep = { sx: isFinite(sx) ? sx : 0, sy: isFinite(sy) ? sy : 0 };
    document.body.classList.remove('nav-on');
    clearMarks();
    maskAlign.classList.remove('show');
    btnScanStop.textContent = '停止';
    scanBar.classList.add('show');

    let okN = 0, badN = 0, fatal = '', firstErr = '';
    try{
      for(let i = 0; i < pts.length && !scanStop; i++){
        const p = pts[i];
        const tag = '#' + (i + 1) + ' / ' + pts.length;
        setMark(p.row, p.col, 'run', what + '中…');
        scanText.textContent = what + ' ' + tag + '：移动中…';

        // 抬 Z → 平移 → 降到零触点高度
        const liftZ = Math.min(256, Math.max(pos.z, zeroPos.z) + liftH());
        const dist = Math.hypot(p.x - pos.x, p.y - pos.y);
        await scanMove([
          'G1 Z' + liftZ + ' F1200',
          'G1 X' + p.x + ' Y' + p.y + ' F12000',
          'G1 Z' + zeroPos.z + ' F1200'
        ], Math.abs(liftZ - pos.z) / 20 + dist / 200 + Math.abs(zeroPos.z - liftZ) / 20);
        pos = { x: p.x, y: p.y, z: zeroPos.z };
        boardIdx = i;
        if(scanStop){ removeMark(p.row, p.col); break; }

        // 向下压紧
        scanText.textContent = what + ' ' + tag + '：下压 ' + press.toFixed(1) + ' mm…';
        await scanMove(['G1 Z' + pressZ + ' F600'], press / 10);
        pos.z = pressZ;

        // 读信息：失败每秒重试，最多 SCAN_TRIES 次
        let res = null, tries = 0;
        while(tries < SCAN_TRIES && !scanStop){
          tries++;
          scanText.textContent = what + ' ' + tag + '：读芯片信息 第 ' + tries + '/' + SCAN_TRIES + ' 次…';
          res = await probeChip();
          if(res.ok) break;
          if(tries < SCAN_TRIES) await sleep(1000);
        }
        if(scanStop && !(res && res.ok)){
          removeMark(p.row, p.col);
          break;
        }

        if(res && res.ok){
          let fl = null;
          if(doFlash){
            scanText.textContent = '烧录 ' + tag + '：烧录中…';
            fl = await flashFw(tag);
            // 偶发的连接/开始/写入超时：同一块板原地重试（最多再 2 次）；固件/次数/编号类错误不重试
            for(let k = 1; k <= 2 && !fl.ok && !scanStop; k++){
              const e = String(fl.err || '');
              if(/次数|固件错误|编号|参数|忙|等待响应超时/.test(e)) break;
              scanText.textContent = '烧录 ' + tag + '：失败（' + e + '），2 秒后重试 ' + k + '/2…';
              await sleep(2000);
              fl = await flashFw(tag);
            }
          }
          if(!fl || fl.ok){
            okN++;
            let tip = infoTitle(res.resp);
            if(fl && fl.resp && fl.resp.sec) tip = '烧录完成（' + fl.resp.sec + ' 秒）\n' + tip;
            setMark(p.row, p.col, 'ok', tip);
            scanResults.push({ idx: i + 1, row: p.row, col: p.col, ok: true, tries: tries, info: res.resp });
          }else{
            badN++;
            if(!firstErr) firstErr = '#' + (i + 1) + ' 烧录失败：' + fl.err;
            setMark(p.row, p.col, 'bad', '烧录失败：' + fl.err + '\n' + infoTitle(res.resp));
            scanResults.push({ idx: i + 1, row: p.row, col: p.col, ok: false, tries: tries, err: fl.err });
            // 等待超时：设备可能仍在烧录，继续发命令只会"设备忙"，直接中止
            if(fl.err.indexOf('超时') >= 0){ fatal = '等待烧录结果超时（设备可能仍在烧录）'; break; }
          }
        }else{
          badN++;
          const why = res ? res.err : '未读取';
          setMark(p.row, p.col, 'bad', '读取失败（' + tries + ' 次）：' + why);
          scanResults.push({ idx: i + 1, row: p.row, col: p.col, ok: false, tries: tries, err: why });
        }
      }
    }catch(err){
      fatal = String(err && err.message ? err.message : err);
    }

    // 收尾：抬起探针（避免压着板子），重新打开弹窗
    try{
      const liftZ = Math.min(256, zeroPos.z + liftH());
      if(pos.z < liftZ){
        await scanMove(['G1 Z' + liftZ + ' F1200'], Math.abs(liftZ - pos.z) / 20);
        pos.z = liftZ;
      }
    }catch(err){ /* 忽略 */ }

    scanning = false;
    const summary = (fatal ? ('出错中止：' + fatal + '；') : (scanStop ? '已停止；' : what + '完成；')) +
                    '成功 ' + okN + ' · 失败 ' + badN + ' · 共 ' + pts.length + ' 块' +
                    (firstErr ? '；' + firstErr : '');
    btnScanStop.textContent = '关闭';
    syncPosInputs();
    setMoveHint(summary);
    if(doFlash){
      // 烧录完成：弹窗保持隐藏，点击小板即可移过去
      cellNav = true;
      document.body.classList.add('nav-on');
      scanText.textContent = summary + '。点击目标板上的小板可移动到该小板';
    }else if(fromBoard){
      // 从板阵页发起：不弹对位窗口，结果留在状态栏
      scanText.textContent = summary;
      setGoStatus(summary);
    }else{
      scanText.textContent = summary;
      showAlignStep(4);
      maskAlign.classList.add('show');
    }
  }

  btnScanAll.addEventListener('click', function(){ runBatch(false); });
  btnAutoFlash.addEventListener('click', function(){ runBatch(true); });

  // 烧录完成后：点击某个小板 → 抬 Z → 平移 → 降到该小板零触点高度（不下压）
  document.addEventListener('click', async function(e){
    if(!cellNav || scanning || navBusy || !zeroPos) return;
    if(maskAlign.classList.contains('show')) return;
    const cell = e.target.closest ? e.target.closest('.board-cell') : null;
    if(!cell) return;
    const row = parseInt(cell.dataset.row, 10);
    const col = parseInt(cell.dataset.col, 10);
    if(!isFinite(row) || !isFinite(col)) return;
    const tx = zeroPos.x + col * navStep.sx;
    const ty = zeroPos.y + row * navStep.sy;
    if(tx < 0 || tx > 256 || ty < 0 || ty > 256){ setMoveHint('目标超出范围'); return; }

    navBusy = true;
    try{
      scanText.textContent = '正在移动到 #' + cell.dataset.idx + '…';
      scanBar.classList.add('show');
      const liftZ = Math.min(256, Math.max(pos.z, zeroPos.z) + liftH());
      const dist = Math.hypot(tx - pos.x, ty - pos.y);
      await scanMove([
        'G1 Z' + liftZ + ' F1200',
        'G1 X' + tx + ' Y' + ty + ' F12000',
        'G1 Z' + zeroPos.z + ' F1200'
      ], Math.abs(liftZ - pos.z) / 20 + dist / 200 + Math.abs(zeroPos.z - liftZ) / 20);
      pos = { x: tx, y: ty, z: zeroPos.z };
      syncPosInputs();
      scanText.textContent = '已移动到 #' + cell.dataset.idx + '（点击其它小板可继续移动）';
    }catch(err){
      scanText.textContent = '移动失败：' + (err && err.message ? err.message : err);
    }finally{
      navBusy = false;
    }
  });

  // ---- 获取芯片信息（探针接触判定）----
  btnChip.addEventListener('click', async function(){
    if(!selectedDev || !selectedFw){
      chipInfo.style.display = '';
      chipInfo.innerHTML = '<div class="ci-bad">请先选择设备和固件</div>';
      return;
    }
    const cname = (fwRom === 'arm') ? 'arm-info' : 'esp-info';

    btnChip.disabled = true;
    chipInfo.style.display = '';
    chipInfo.innerHTML = '<div class="ci-wait">正在探测芯片…</div>';

    try{
      const j = await fetch('/api/mqtt/request', {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body: JSON.stringify({
          id: selectedDev, cmd: {C: cname}, expect: cname, timeout: 12
        })
      }).then(function(r){ return r.json(); });

      if(!j.ok){
        chipInfo.innerHTML = '<div class="ci-bad">探测失败：' +
          (j.error || '未知错误') + '</div>';
        return;
      }
      const resp = j.response || {};
      if(String(resp.ok) !== '1'){
        chipInfo.innerHTML = '<div class="ci-bad">未检测到芯片：' +
          (resp.err || '请调整位置后重试') + '</div>';
        return;
      }

      let html = '<div class="ci-ok">探针已接触，芯片通信正常</div>';
      Object.keys(resp).forEach(function(k){
        if(k === 'C' || k === 'ok') return;
        const label = CHIP_LABELS[k] || k;
        html += '<div class="ci-row"><span class="ci-k">' + label +
                '</span><span class="ci-v">' + resp[k] + '</span></div>';
      });
      chipInfo.innerHTML = html;
    }catch(err){
      chipInfo.innerHTML = '<div class="ci-bad">请求失败：' + err + '</div>';
    }finally{
      btnChip.disabled = false;
    }
  });

  // ---- 写入烧录器：把规划结果写成 .job 推到设备 SD 卡 ----
  function setPushHint(t, bad){
    if(!pushInfo) return;
    pushInfo.style.display = '';
    pushInfo.style.whiteSpace = 'pre-wrap';
    pushInfo.style.color = bad ? '#dc2626' : '#334155';
    pushInfo.textContent = t;
  }

  btnPushJob.addEventListener('click', async function(){
    // 三个触点还没标完：这个「确认」只记录当前触点位置，不做步距校验、不写任务
    if(boardInfo && !alignReady()){
      if(recordAlignPoint()){
        maskAlign.classList.remove('show');
        setYLock(false);
      }
      return;
    }

    btnPushJob.disabled = true;
    setPushHint('正在写入…');
    const r = await pushJobNow();
    btnPushJob.disabled = false;
    setPushHint(r.msg, !r.ok);
    if(r.ok){
      // 写入成功：隐藏弹窗（保留零触点等对准数据），解锁顶部「自动烧录/存储」
      maskAlign.classList.remove('show');
      flowSt.s4 = true;
      refreshFlow();
      setMoveHint('已写入烧录器，可点击顶部「自动烧录/存储」烧录所有小板');
    }
  });

  // 把规划结果写成 .job 推到设备 SD 卡；返回 {ok, msg}
  async function pushJobNow(){
    if(!selectedDev) return { ok:false, msg:'请先选择烧录器' };
    if(!selectedFw)  return { ok:false, msg:'请先选择固件' };
    if(fwRom !== 'arm' && fwRom !== 'esp'){
      return { ok:false, msg:'STM8 暂不支持写入任务（设备端目前只实现了 ARM / ESP 目录）' };
    }
    if(!boardInfo) return { ok:false, msg:'请先创建目标板' };
    if(!zeroPos)   return { ok:false, msg:'请先完成触点对位' };

    const sx = (boardInfo.cols > 1) ? parseFloat(stepXEl.value) : 0;
    const sy = (boardInfo.rows > 1) ? parseFloat(stepYEl.value) : 0;
    if((boardInfo.cols > 1 && !(sx > 0)) || (boardInfo.rows > 1 && !(sy > 0))){
      return { ok:false, msg:'请先完成触点对位' };
    }
    const p = parseFloat(pressHEl.value);
    if(!isFinite(p) || p <= 0) return { ok:false, msg:'压紧高度无效' };

    // 蛇形路径（与「遍历所有触点」一致），保留 1 位小数
    function r1(v){ return Math.round(v * 10) / 10; }
    const pts = [];
    for(let r = 0; r < boardInfo.rows; r++){
      for(let c = 0; c < boardInfo.cols; c++){
        const col = (r % 2 === 0) ? c : (boardInfo.cols - 1 - c);
        pts.push({ x: r1(zeroPos.x + col * sx), y: r1(zeroPos.y + r * sy) });
      }
    }

    const d = new Date();

    let fwItem = null;
    for(let i = 0; i < fwItems.length; i++){
      if(String(fwItems[i].id) === String(selectedFw)){ fwItem = fwItems[i]; break; }
    }

    // 任务文件名 = 固件名去扩展名（与设备端 dpJobName() 同一规则）：
    // 设备凭「同名 .job 是否存在」判断该固件有没有 3D 打印自动控制数据
    let jobName = String(fwItem ? fwItem.name : selectedFw)
                    .replace(/\.[^.\/]*$/, '')
                    .replace(/[^0-9A-Za-z_-]/g, '_')
                    .slice(0, 24);
    if(!jobName) jobName = 'job';
    const job = {
      ver: 1,
      name: jobName,
      created: d.toISOString(),
      firmware: {
        rom: fwRom,
        name: fwItem ? String(fwItem.name) : '',
        list_id: parseInt(selectedFw, 10) || 0
      },
      motion: {
        home: 'G28',
        start:  { x: START_X, y: START_Y, z: SAFE_Z },
        zero:   { x: zeroPos.x, y: zeroPos.y, z: zeroPos.z },
        corner: { x: r1(zeroPos.x + (boardInfo.cols - 1) * sx),
                  y: r1(zeroPos.y + (boardInfo.rows - 1) * sy),
                  z: zeroPos.z },
        press: p,
        lift: liftH()
      },
      board: { cols: boardInfo.cols, rows: boardInfo.rows, total: boardInfo.total },
      step:  { x: sx, y: sy },
      path:  pts
    };

    try{
      const r = await fetch('/api/job/push', {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body: JSON.stringify({ id: selectedDev, job: job })
      });
      const j = await r.json();
      if(!j.ok) return { ok:false, msg:'写入失败：' + (j.error || '未知错误') };
      return { ok:true,
               msg:'已写入 ' + j.path + '\n共 ' + j.size + ' 字节 / ' +
                   j.chunks + ' 块 · ' + pts.length + ' 个触点' };
    }catch(err){
      return { ok:false, msg:'请求失败：' + err };
    }
  }

  // 移动距离快捷选项
  distOpts.addEventListener('click', function(e){
    const b = e.target.closest('.opt');
    if(!b) return;
    moveDist = parseFloat(b.dataset.d);
    distOpts.querySelectorAll('.opt').forEach(function(x){
      x.classList.toggle('active', x === b);
    });
  });

  // 6 个方向按钮
  document.querySelectorAll('.jog').forEach(function(btn){
    btn.addEventListener('click', async function(){
      if(moving) return;

      const axis = btn.dataset.axis;
      if(yLocked && axis === 'y'){ setMoveHint('Y 轴已锁定（对位同一行小板）'); return; }
      const dir  = parseInt(btn.dataset.dir, 10);
      const next = pos[axis] + dir * moveDist;

      if(next < 0 || next > 256){
        setMoveHint('超出范围（0 ~ 256 mm）');
        return;
      }

      const speed = (axis === 'z') ? 600 : 1800;
      const gcode = 'G90\nG1 ' + axis.toUpperCase() + next + ' F' + speed;

      moving = true;
      const all = document.querySelectorAll('.jog');
      all.forEach(function(b){ b.disabled = true; });
      setMoveHint('移动中…');

      try{
        const j = await sendGcode(gcode);
        if(!j.ok){
          setMoveHint('移动失败：' + (j.error || '未知错误'));
        }else{
          pos[axis] = next;
          syncPosInputs();
          setMoveHint(alignMoveHint());
        }
      }catch(err){
        setMoveHint('请求失败：' + err);
      }finally{
        // 按距离估算解锁时间，避免连点
        const ms = Math.max(400, (moveDist / (speed / 60)) * 1000 + 400);
        setTimeout(function(){
          moving = false;
          all.forEach(function(b){
            b.disabled = yLocked && b.dataset.axis === 'y';
          });
        }, ms);
      }
    });
  });

  // 尺寸一变就重新量（字体渲染、滚动条出现、容器变宽都能盖到）
  function observeWrap(){
    const wrap = document.getElementById('boardWrap');
    if(!wrap || typeof ResizeObserver === 'undefined') return;
    if(wrapRO) wrapRO.disconnect();
    wrapRO = new ResizeObserver(function(){
      if(boardInfo) buildGaps();
    });
    wrapRO.observe(wrap);
  }

  function renderBoard(b){
    const per = b.contacts_per_board || 4;

    // 每个小板的 4 个触点
    let dots = '';
    for(let k = 1; k <= per; k++){
      dots += '<span class="contact" title="触点 ' + k + '"></span>';
    }

    // 横向 cols 列，纵向 rows 行；第 1 行在最上面
    let cells = '';
    let n = 0;
    for(let r = 0; r < b.rows; r++){
      for(let c = 0; c < b.cols; c++){
        n++;
        cells +=
          '<div class="board-cell" data-row="' + r + '" data-col="' + c + '" data-idx="' + n + '">' +
            '<span class="cell-idx">#' + n + '</span>' +
            '<div class="contacts">' + dots + '</div>' +
          '</div>';
      }
    }

    ph.classList.add('filled');
    ph.innerHTML =
      '<div class="board-head">' +
        '<div class="title">目标板</div>' +
        '<div class="meta">横向 <b>' + b.cols + '</b> 列 · 纵向 <b>' + b.rows + '</b> 行 · ' +
          '共 <b>' + b.total + '</b> 个小板</div>' +
        '<button class="board-edit" id="btnBoardEdit">修改</button>' +
        '<div class="align-acts">' +
          '<button class="board-align" id="btnAlign1">对位 1# 小板</button>' +
          '<button class="board-align" id="btnAlignH">对位 ' + b.cols + '# 小板</button>' +
          '<button class="board-align" id="btnAlignT">对位 ' + b.total + '# 小板</button>' +
        '</div>' +
      '</div>' +
      '<div class="board-canvas">' +
        '<div class="canvas-tip">' +
          '<span class="legend"><i></i> 模拟烧录触点（每板 ' + per + ' 个）</span>' +
          '<span>依次对位 1#、横向最后、矩阵最后 3 个小板，自动算出全部触点位置</span>' +
        '</div>' +
        '<div class="go-acts" id="alignGoActs" style="display:none">' +
          '<span class="go-label">已对位完成，可前往：</span>' +
          '<button class="board-align" id="btnGo1">1# 小板</button>' +
          '<button class="board-align" id="btnGoH">' + b.cols + '# 小板</button>' +
          '<button class="board-align" id="btnGoT">' + b.total + '# 小板</button>' +
          '<button class="board-align" id="btnTraverseAll">遍历所有小板</button>' +
          '<button class="board-align" id="btnReadAll">读取所有小板信息</button>' +
          '<button class="board-align" id="btnAlignDone">对位完成</button>' +
          '<span class="go-status" id="goStatus"></span>' +
        '</div>' +
        '<div class="board-wrap" id="boardWrap">' +
          '<div class="board-grid" id="boardGrid">' + cells + '</div>' +
          '<svg class="overlay" id="overlay"></svg>' +
          '<div class="tags" id="tags"></div>' +
        '</div>' +
      '</div>';

    const grid = document.getElementById('boardGrid');
    grid.style.gridTemplateColumns = 'repeat(' + b.cols + ', minmax(96px, 170px))';

    const oldB = boardInfo;
    boardInfo = b;
    // 板阵尺寸变了：旧的三点记录已失效，重新对位
    if(!oldB || oldB.cols !== b.cols || oldB.rows !== b.rows) resetBoardPoints();
    updateAlignBtn();

    const elA1 = document.getElementById('btnAlign1');
    if(elA1) elA1.addEventListener('click', function(){ openAlignTarget('first'); });
    const elAH = document.getElementById('btnAlignH');
    if(elAH) elAH.addEventListener('click', function(){ openAlignTarget('hlast'); });
    const elAT = document.getElementById('btnAlignT');
    if(elAT) elAT.addEventListener('click', function(){ openAlignTarget('tlast'); });
    const elG1 = document.getElementById('btnGo1');
    if(elG1) elG1.addEventListener('click', function(){ goToAligned('first', elG1); });
    const elGH = document.getElementById('btnGoH');
    if(elGH) elGH.addEventListener('click', function(){ goToAligned('hlast', elGH); });
    const elGT = document.getElementById('btnGoT');
    if(elGT) elGT.addEventListener('click', function(){ goToAligned('tlast', elGT); });
    const elTA = document.getElementById('btnTraverseAll');
    if(elTA) elTA.addEventListener('click', function(){ traverseAllBoards(elTA); });
    const elRA = document.getElementById('btnReadAll');
    if(elRA) elRA.addEventListener('click', function(){ readAllChips(elRA); });
    const elAD = document.getElementById('btnAlignDone');
    if(elAD) elAD.addEventListener('click', function(){ finishAlign(elAD); });
    const elBE = document.getElementById('btnBoardEdit');
    if(elBE) elBE.addEventListener('click', openModal);

    // 首帧布局不稳定（滚动条 / 字体 / 缩放），双帧后再量，并持续监听尺寸
    requestAnimationFrame(function(){
      requestAnimationFrame(function(){
        buildGaps();
        observeWrap();
      });
    });
  }

  /* ---------- MQTT 设备 ---------- */
  const btnMqtt     = document.getElementById('btnMqtt');
  const maskMqtt    = document.getElementById('maskMqtt');
  const mqttDot     = document.getElementById('mqttDot');
  const mqttState   = document.getElementById('mqttStateText');
  const mqttDevices = document.getElementById('mqttDevices');
  const mqttDevId   = document.getElementById('mqttDevId');
  const mqttLog     = document.getElementById('mqttLog');
  const mqttResult  = document.getElementById('mqttResult');
  const mqttHost    = document.getElementById('mqttHost');
  const mqttPort    = document.getElementById('mqttPort');
  const mqttUser    = document.getElementById('mqttUser');
  const mqttPass    = document.getElementById('mqttPass');
  const mqttTls     = document.getElementById('mqttTls');
  const mqttStart   = document.getElementById('mqttListStart');

  let mqttTimer = null;
  let mqttCfgOk = false;
  let mqttSince = 0;

  function mqttTime(ts){
    const d = new Date(ts * 1000);
    function p(n){ return (n < 10 ? '0' : '') + n; }
    return p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
  }

  function mqttRenderDevices(list){
    mqttDevices.innerHTML = '';
    if(!list.length){
      const s = document.createElement('span');
      s.style.fontSize = '12px';
      s.style.color = '#94a3b8';
      s.textContent = '暂无设备（设备连上同一 broker 后会出现在这里）';
      mqttDevices.appendChild(s);
      return;
    }

    if(!mqttDevId.value.trim()) mqttDevId.value = list[0].id;

    list.forEach(function(d){
      const b = document.createElement('button');
      b.className = 'mqtt-dev' + (d.id === mqttDevId.value.trim() ? ' active' : '');
      const dot = document.createElement('i');
      if(d.online) dot.className = 'on';
      b.appendChild(dot);
      b.appendChild(document.createTextNode(d.id));
      if(d.ver){
        const v = document.createElement('span');
        v.style.color = '#94a3b8';
        v.textContent = d.ver;
        b.appendChild(v);
      }
      b.title = d.online
        ? ('最后活跃 ' + d.age + ' 秒前')
        : ('已 ' + Math.round((d.age || 0) / 60) + ' 分钟无消息');
      b.addEventListener('click', function(){
        mqttDevId.value = d.id;
        mqttRenderDevices(list);
      });
      mqttDevices.appendChild(b);
    });
  }

  function mqttRenderLog(events){
    const rows = (events || []).filter(function(e){ return e.ts >= mqttSince; });
    mqttLog.innerHTML = '';
    if(!rows.length){
      mqttLog.textContent = '（暂无消息）';
      return;
    }
    rows.forEach(function(e){
      const row = document.createElement('div');
      const t = document.createElement('span');
      t.className = 't';
      t.textContent = mqttTime(e.ts);
      const c = document.createElement('span');
      c.className = 'up';
      c.textContent = ' ↑' + (e.c || '?');
      const x = document.createElement('span');
      x.textContent = ' ' + e.text;
      row.appendChild(t);
      row.appendChild(c);
      row.appendChild(x);
      mqttLog.appendChild(row);
    });
  }

  function mqttRenderStatus(st){
    if(st.connected){
      mqttDot.className = 'mqtt-dot on';
      mqttState.textContent = '已连接 ' + st.host + ':' + st.port +
                              (st.tls ? '（TLS）' : '');
    }else if(st.connecting){
      mqttDot.className = 'mqtt-dot';
      mqttState.textContent = '连接中…';
    }else if(st.configured){
      mqttDot.className = 'mqtt-dot err';
      mqttState.textContent = '未连接' + (st.error ? '：' + st.error : '');
    }else{
      mqttDot.className = 'mqtt-dot';
      mqttState.textContent = '未配置服务器';
    }

    if(!mqttCfgOk){
      mqttHost.value = st.host || '';
      mqttPort.value = st.port || 1883;
      mqttUser.value = st.username || '';
      mqttTls.checked = !!st.tls;
      mqttCfgOk = true;
    }

    mqttRenderDevices(st.devices || []);
    mqttRenderLog(st.events || []);
  }

  async function mqttRefresh(){
    try{
      const r = await fetch('/api/mqtt/status');
      const st = await r.json();
      mqttRenderStatus(st);
    }catch(err){
      mqttDot.className = 'mqtt-dot err';
      mqttState.textContent = '状态请求失败：' + err;
    }
  }

  function mqttOpen(){
    mqttCfgOk = false;
    maskMqtt.classList.add('show');
    mqttRefresh();
    if(mqttTimer) clearInterval(mqttTimer);
    mqttTimer = setInterval(mqttRefresh, 2000);
  }

  function mqttClose(){
    maskMqtt.classList.remove('show');
    if(mqttTimer){
      clearInterval(mqttTimer);
      mqttTimer = null;
    }
  }

  async function mqttPost(url, body){
    const r = await fetch(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body)
    });
    return await r.json();
  }

  function mqttNeedDevice(){
    const id = mqttDevId.value.trim();
    if(!id){
      mqttResult.textContent = '请先选择设备或填写设备 ID';
      return '';
    }
    return id;
  }

  btnMqtt.addEventListener('click', mqttOpen);
  document.getElementById('btnMqttClose').addEventListener('click', mqttClose);
  maskMqtt.addEventListener('mousedown', function(e){
    if(e.target === maskMqtt) mqttClose();
  });

  document.getElementById('btnMqttClear').addEventListener('click', function(){
    mqttSince = Date.now() / 1000;
    mqttLog.textContent = '（暂无消息）';
  });

  document.getElementById('btnMqttSave').addEventListener('click', async function(){
    const host = mqttHost.value.trim();
    if(!host){
      mqttResult.textContent = '请填写 broker 地址';
      return;
    }
    mqttResult.textContent = '保存并连接…';
    try{
      const j = await mqttPost('/api/mqtt/config', {
        host: host,
        port: parseInt(mqttPort.value, 10) || 1883,
        username: mqttUser.value.trim(),
        password: mqttPass.value,
        tls: mqttTls.checked
      });
      if(!j.ok){
        mqttResult.textContent = '保存失败：' + (j.error || '未知错误');
        return;
      }
      mqttPass.value = '';
      mqttCfgOk = false;
      mqttRenderStatus(j.status);
      mqttResult.textContent = '已保存，正在连接…';
    }catch(err){
      mqttResult.textContent = '请求失败：' + err;
    }
  });

  document.querySelectorAll('[data-mqtt-cmd]').forEach(function(btn){
    btn.addEventListener('click', async function(){
      const kind = btn.dataset.mqttCmd;
      const devId = mqttNeedDevice();
      if(!devId) return;

      const start = parseInt(mqttStart.value, 10) || 1;
      mqttResult.textContent = '发送中…';

      try{
        if(kind === 'custom'){
          const text = prompt('输入 JSON 命令', '{"C":"getV"}');
          if(!text){ mqttResult.textContent = ''; return; }
          let cmd;
          try{
            cmd = JSON.parse(text);
          }catch(err){
            mqttResult.textContent = 'JSON 错误：' + err;
            return;
          }
          const j = await mqttPost('/api/mqtt/send', {id: devId, cmd: cmd});
          mqttResult.textContent = j.ok ? '已发送：' + JSON.stringify(cmd)
                                        : '失败：' + (j.error || '未知错误');
          return;
        }

        if(kind === 'esp-write'){
          const j = await mqttPost('/api/mqtt/send', {
            id: devId,
            cmd: {C: 'esp-write', listID: String(start)}
          });
          mqttResult.textContent = j.ok ? '已下发烧录命令，进度见下方消息'
                                        : '失败：' + (j.error || '未知错误');
          return;
        }

        const cmd = {C: kind};
        if(kind === 'esp-list' || kind === 'arm-list') cmd.start = String(start);

        const j = await mqttPost('/api/mqtt/request', {
          id: devId,
          cmd: cmd,
          expect: kind,
          timeout: kind === 'esp-info' ? 8 : 5
        });
        if(!j.ok){
          mqttResult.textContent = '失败：' + (j.error || '未知错误');
        }else{
          mqttResult.textContent = '响应：' + JSON.stringify(j.response);
        }
      }catch(err){
        mqttResult.textContent = '请求失败：' + err;
      }
    });
  });
})();
</script>
</body>
</html>
"""


@app.get("/")
def index():
    return Response(INDEX_HTML, mimetype="text/html; charset=utf-8")


@app.get("/files/<path:name>")
def serve_file(name):
    """教程视频等静态资源（file 目录，支持 Range 拖动播放）。"""
    return send_from_directory(os.path.join(os.path.dirname(os.path.abspath(__file__)), "file"), name)


@app.post("/api/board")
def api_create_board():
    """创建目标板：校验尺寸参数，下一版在这里生成点位。"""
    data = request.get_json(silent=True) or {}
    try:
        cols = int(data.get("cols"))
        rows = int(data.get("rows"))
        height = float(data.get("height"))
        press_height = float(data.get("press_height"))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="横向/纵向必须是整数，高度必须是数字")

    if not (MIN_COUNT <= cols <= MAX_COUNT and MIN_COUNT <= rows <= MAX_COUNT):
        return jsonify(ok=False, error=f"数量必须在 {MIN_COUNT}~{MAX_COUNT} 之间")

    if not (0 <= height <= MAX_HEIGHT and 0 <= press_height <= MAX_HEIGHT):
        return jsonify(ok=False, error=f"高度必须在 0~{MAX_HEIGHT} mm 之间")

    return jsonify(ok=True, board={
        "cols": cols,
        "rows": rows,
        "total": cols * rows,
        "height": round(height, 1),
        "press_height": round(press_height, 1),
        "contacts_per_board": CONTACTS_PER_BOARD,
    })


@app.post("/api/home")
def api_home():
    """发 G28 让打印机回零（不等待完成，前端轮询 /api/printer）"""
    ok = bambu.send_gcode("G28")
    return jsonify(ok=ok, error=None if ok else (bambu.last_error or "发送失败"))


@app.get("/api/printer")
def api_printer():
    """返回打印机最新状态（home_flag 位解析为 X/Y/Z）"""
    return jsonify(bambu.snapshot())


@app.get("/api/printer/config")
def api_printer_cfg_get():
    """读取已保存的打印机配置（密码不回显）"""
    return jsonify(ok=True, printer={
        "type": printer_cfg.get("type", "a1"),
        "host": printer_cfg.get("host", ""),
        "sn":   printer_cfg.get("sn", ""),
        "code_set": bool(printer_cfg.get("code")),
    })


@app.post("/api/printer/config")
def api_printer_cfg_set():
    """保存打印机信息并立即尝试连接"""
    data = request.get_json(silent=True) or {}
    ok, err = _apply_printer(str(data.get("type") or "a1").strip(),
                             str(data.get("host") or "").strip(),
                             str(data.get("code") or "").strip(),
                             str(data.get("sn") or "").strip())
    if not ok:
        return jsonify(ok=False, error=err)
    return jsonify(ok=True, printer={
        "type": printer_cfg["type"], "host": printer_cfg["host"],
        "sn": printer_cfg["sn"], "code_set": True,
    })


def _apply_printer(ptype, host, code, sn):
    """校验 + 连接 + 保存打印机配置；返回 (ok, error)"""
    global bambu, printer_cfg

    if ptype != "a1":
        return False, "目前仅支持拓竹 A1"
    if not host or not code or not sn:
        return False, "请填写密码、IP 和序列号"
    if not re.match(r"^[0-9A-Za-z.\-]{1,64}$", host):
        return False, "IP 地址格式不正确"
    if not re.match(r"^\d{6,12}$", code):
        return False, "访问码应为 6~12 位数字"
    if not re.match(r"^[0-9A-Za-z]{6,32}$", sn):
        return False, "序列号格式不正确"

    # 与当前配置完全一致且已连上 → 不重连
    same = (printer_cfg.get("host") == host and printer_cfg.get("code") == code
            and printer_cfg.get("sn") == sn)
    if same and bambu.ensure(timeout=3.0):
        return True, ""

    # 先建新连接试通；失败则保留原连接不动
    old_link = bambu
    new_link = BambuLink(host, BAMBU_PORT, code, sn)
    if not new_link.ensure(timeout=8.0):
        try:
            new_link.close()
        except Exception:
            pass
        return False, "未连接，检查本电脑与打印机是否处于同一内网，及填写的打印机信息"

    try:
        old_link.close()
    except Exception:
        pass
    bambu = new_link

    printer_cfg = {"type": ptype, "host": host, "code": code, "sn": sn}
    save_printer_cfg(printer_cfg)
    return True, ""


@app.post("/api/job/load")
def api_job_load():
    """选好烧录器 + 固件后：读设备上已存的 .job，并用其中的打印机信息自动连接打印机

    访问码只在 设备 → 本服务 之间传递，不返回浏览器。
    """
    data = request.get_json(silent=True) or {}
    dev_id = str(data.get("id") or "").strip()
    name = str(data.get("name") or "").strip()
    rom = str(data.get("rom") or "").strip()
    if not DEV_ID_RE.match(dev_id):
        return jsonify(ok=False, error="设备 ID 无效")
    if not name or rom not in ("arm", "esp"):
        return jsonify(ok=False, error="固件参数无效")

    resp, err = devlink.request(dev_id, {"C": "job-get", "name": name, "rom": rom},
                                expect="job-get", timeout=6.0)
    if err:
        return jsonify(ok=False, error=err)
    if str(resp.get("ok")) != "1":
        return jsonify(ok=True, found=False, reason=str(resp.get("err") or ""))

    def fnum(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    zero = resp.get("zero") if isinstance(resp.get("zero"), list) else []
    step = resp.get("step") if isinstance(resp.get("step"), list) else []
    out = {
        "found": True,
        "zero": [fnum(v) for v in zero[:3]],
        "press": fnum(resp.get("press")),
        "lift": fnum(resp.get("lift")),
        "step": [fnum(v) for v in step[:2]],
        "cols": int(fnum(resp.get("cols")) or 0),
        "rows": int(fnum(resp.get("rows")) or 0),
    }

    host = str(resp.get("host") or "").strip()
    code = str(resp.get("code") or "").strip()
    sn = str(resp.get("sn") or "").strip()
    if host and code and sn:
        pok, perr = _apply_printer("a1", host, code, sn)
        out["printer"] = {"host": host, "sn": sn, "connected": pok,
                          "error": perr}
    else:
        out["printer"] = None
    return jsonify(ok=True, **out)


MOVE_CHARS_RE = re.compile(r"^[A-Za-z0-9.\s\-]+$")
MOVE_CMDS_RE  = re.compile(r"^(G0|G1|G4|G28|G90|G91|M400)\b")


@app.post("/api/move")
def api_move():
    """下发运动类 G-code（白名单校验）"""
    data = request.get_json(silent=True) or {}
    gcode = (data.get("gcode") or "").strip()

    if not gcode:
        return jsonify(ok=False, error="空指令")
    if len(gcode) > 300:
        return jsonify(ok=False, error="指令过长")
    if not MOVE_CHARS_RE.match(gcode):
        return jsonify(ok=False, error="指令含非法字符")

    for line in gcode.splitlines():
        cmd = line.strip().upper()
        if cmd and not MOVE_CMDS_RE.match(cmd):
            return jsonify(ok=False, error="仅允许 G0/G1/G28/G90/G91/M400")

    ok = bambu.send_gcode(gcode)
    return jsonify(ok=ok, error=None if ok else (bambu.last_error or "发送失败"))


# ---------------- 设备 MQTT 接口 ----------------
DEV_ID_RE = re.compile(r"^[0-9A-Za-z]{1,32}$")


def _mqtt_payload():
    data = request.get_json(silent=True) or {}
    dev_id = str(data.get("id") or "").strip()
    cmd = data.get("cmd")
    if not DEV_ID_RE.match(dev_id):
        return data, None, None, "设备 ID 无效"
    if not isinstance(cmd, dict) or not str(cmd.get("C") or ""):
        return data, None, None, "命令必须是带 C 字段的 JSON 对象"
    if len(json.dumps(cmd, ensure_ascii=False)) > 4096:
        return data, None, None, "命令过长"
    return data, dev_id, cmd, None


@app.get("/api/mqtt/progress")
def api_mqtt_progress():
    p = devlink.progress
    if not p or time.time() - p["ts"] > 20:
        return jsonify(ok=True, active=False)
    return jsonify(ok=True, active=True, pct=p["pct"], firmware=p["firmware"],
                   age=round(time.time() - p["ts"], 1))


@app.get("/api/mqtt/status")
def api_mqtt_status():
    return jsonify(devlink.status())


@app.post("/api/mqtt/config")
def api_mqtt_config():
    data = request.get_json(silent=True) or {}
    host = str(data.get("host") or "").strip()
    if not host:
        return jsonify(ok=False, error="服务器地址不能为空")
    try:
        port = int(data.get("port") or 1883)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="端口必须是数字")
    if not (1 <= port <= 65535):
        return jsonify(ok=False, error="端口必须在 1~65535 之间")

    # 内置 broker 的账号是 mqtt_passwd；网页里改了用户名/密码要同步
    try:
        from mqtt_broker import broker as mqtt_broker, write_password
        user = str(data.get("username") or "").strip()
        pwd = data.get("password") or ""
        if user and pwd and not mqtt_broker.external:
            write_password(user, pwd)
            mqtt_broker.restart()
    except Exception as e:
        print("[BROKER] 同步账号失败:", e)

    devlink.configure({
        "host": host,
        "port": port,
        "username": data.get("username") or "",
        "password": data.get("password") or "",
        "tls": bool(data.get("tls")),
        "tls_insecure": True,
    })
    return jsonify(ok=True, status=devlink.status())


@app.post("/api/mqtt/send")
def api_mqtt_send():
    _data, dev_id, cmd, err = _mqtt_payload()
    if err:
        return jsonify(ok=False, error=err)
    ok, err = devlink.publish(dev_id, cmd)
    return jsonify(ok=ok, error=err)


@app.post("/api/mqtt/request")
def api_mqtt_request():
    data, dev_id, cmd, err = _mqtt_payload()
    if err:
        return jsonify(ok=False, error=err)
    try:
        timeout = float(data.get("timeout") or 5.0)
    except (TypeError, ValueError):
        timeout = 5.0
    timeout = min(300.0, max(1.0, timeout))      # 烧录命令是阻塞的，可能要几十秒
    expect = str(data.get("expect") or cmd.get("C") or "")

    resp, err = devlink.request(dev_id, cmd, expect=expect, timeout=timeout)
    if err:
        return jsonify(ok=False, error=err)
    return jsonify(ok=True, response=resp)


# ---------------- job 写入设备 SD 卡 ----------------
JOB_NAME_RE   = re.compile(r"^[0-9A-Za-z_\-]{1,32}$")
JOB_MAX_BYTES = 512 * 1024
JOB_CHUNK     = 1500        # 每块原始字节（base64 后约 2 KB，设备缓冲 4.6 KB）

JOB_ERR_TEXT = {
    "busy":          "设备正在接收其它任务",
    "bad name":      "任务名不合法",
    "bad size":      "任务大小不合法",
    "exists":        "SD 卡上已有同名任务，请换一个名字",
    "open fail":     "打不开 SD 卡上的文件（检查 SD 卡）",
    "no job":        "设备没有在接收任务",
    "empty":         "空数据块",
    "nomem":         "设备内存不足",
    "bad b64":       "数据解码失败",
    "write fail":    "写 SD 卡失败",
    "size mismatch": "写入字节数不符（文件已删除）",
}


def _job_err(resp):
    raw = str((resp or {}).get("err") or "")
    return JOB_ERR_TEXT.get(raw) or (raw or "未知错误")


def _job_base(fw_name):
    """固件名 → 任务文件名（与设备端 job_file.cpp 的 dpJobName 完全一致）

    去扩展名 → 只保留 [0-9A-Za-z_-]，其它字符换 '_' → 最多 24 字符
    例：demo-v1.2.bin → demo-v1_2
    """
    base = str(fw_name or "").strip()
    if "." in base:
        base = base.rsplit(".", 1)[0]
    out = "".join(c if (c.isascii() and (c.isalnum() or c in "_-")) else "_"
                  for c in base)[:24]
    return out or "job"


@app.post("/api/job/push")
def api_job_push():
    """把规划好的任务写成 .job 文件，分块推送到设备 SD 卡

    协议：job-begin → job-chunk × N → job-end（每步都等设备回执）
    rom=arm → /S-BIN，rom=esp → /U-BIN
    """
    data = request.get_json(silent=True) or {}
    dev_id = str(data.get("id") or "").strip()
    job = data.get("job")

    if not DEV_ID_RE.match(dev_id):
        return jsonify(ok=False, error="设备 ID 无效")
    if not isinstance(job, dict):
        return jsonify(ok=False, error="job 必须是 JSON 对象")

    name = str(job.get("name") or "").strip()
    if not JOB_NAME_RE.match(name):
        return jsonify(ok=False, error="任务名只能是字母/数字/下划线/减号（1~32 位）")

    fw = job.get("firmware") if isinstance(job.get("firmware"), dict) else {}
    rom = str(fw.get("rom") or "").strip()
    if rom not in ("arm", "esp"):
        return jsonify(ok=False, error="固件类型只能是 arm 或 esp（STM8 暂不支持）")

    # ★ 任务文件名跟「固件条目」同名（设备端按此规则找）：
    #   包目录 firmware → /U-BIN/firmware/firmware.job；散文件 demo.bin → /U-BIN/demo.job
    name = _job_base(fw.get("name") or name)
    job["name"] = name

    # 打印机信息由本机配置补齐（访问码不经过浏览器）
    if printer_cfg.get("host") and printer_cfg.get("sn"):
        # printer 放最前：设备端 dpJobLoad 只读文件开头 ~1.4KB，板数多时放末尾会读不到
        job = {"printer": {
            "type": printer_cfg.get("type") or "a1",
            "host": printer_cfg.get("host"),
            "code": printer_cfg.get("code") or "",
            "user": "bblp",
            "sn":   printer_cfg.get("sn"),
        }, **{k: v for k, v in job.items() if k != "printer"}}

    payload = json.dumps(job, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    if len(payload) > JOB_MAX_BYTES:
        return jsonify(ok=False,
                       error="job 数据过大（%d KB，上限 %d KB）" %
                             (len(payload) // 1024, JOB_MAX_BYTES // 1024))

    # ① 开始（over=1：同一固件的旧任务直接替换）
    resp, err = devlink.request(
        dev_id,
        {"C": "job-begin", "name": name, "rom": rom,
         "fw": str(fw.get("name") or ""),
         "size": len(payload), "over": 1},
        expect="job-begin", timeout=8.0)
    if err:
        return jsonify(ok=False, error=err)
    if str(resp.get("ok")) != "1":
        return jsonify(ok=False, error="设备拒绝：%s" % _job_err(resp))

    path = str(resp.get("path") or "")
    total = len(payload)
    chunks = (total + JOB_CHUNK - 1) // JOB_CHUNK
    _mqtt_log("job 开始 %s（%d 字节 / %d 块）" % (path, total, chunks))

    # ② 分块
    for i in range(chunks):
        piece = payload[i * JOB_CHUNK:(i + 1) * JOB_CHUNK]
        resp, err = devlink.request(
            dev_id,
            {"C": "job-chunk", "seq": i + 1,
             "data": base64.b64encode(piece).decode("ascii")},
            expect="job-chunk", timeout=10.0)
        if err:
            return jsonify(ok=False, path=path,
                           error="第 %d/%d 块发送失败：%s" % (i + 1, chunks, err))
        if str(resp.get("ok")) != "1":
            return jsonify(ok=False, path=path,
                           error="第 %d/%d 块被拒：%s" % (i + 1, chunks, _job_err(resp)))

    # ③ 结束（设备会核对字节数，不符则删除文件）
    resp, err = devlink.request(dev_id, {"C": "job-end"},
                                expect="job-end", timeout=12.0)
    if err:
        return jsonify(ok=False, path=path, error="收尾确认失败：%s" % err)
    if str(resp.get("ok")) != "1":
        return jsonify(ok=False, path=path, error="写入失败：%s" % _job_err(resp))

    size = int(resp.get("size") or total)
    _mqtt_log("job 写入完成 %s（%d 字节）" % (path, size))
    return jsonify(ok=True, path=path, size=size, chunks=chunks, name=name)


@app.get("/api/mqtt/devices")
def api_mqtt_devices():
    """列出已连接的设备；缺版本的现场发 getV 查一次（附带电脑端 MQTT 状态，便于排查）"""
    devlink.discover()               # 广播 + 验证已知设备，不依赖设备心跳
    st = devlink.status()
    out = []
    for d in st.get("devices", []):
        if not d.get("online"):
            continue
        ver = d.get("ver") or ""
        if not ver and d.get("online"):
            resp, _err = devlink.request(d["id"], {"C": "getV"},
                                         expect="getV", timeout=3.0)
            if isinstance(resp, dict):
                ver = str(resp.get("re") or "")
        out.append({
            "id": d.get("id", ""),
            "ver": ver,
            "online": bool(d.get("online")),
            "age": d.get("age", 0),
        })
    return jsonify(ok=True, devices=out,
                   mqtt={
                       "connected": bool(st.get("connected")),
                       "host": st.get("host") or "",
                       "port": st.get("port") or 1883,
                       "error": st.get("error") or "",
                   })


if __name__ == "__main__":
    print(f"路径规划服务启动： http://{HOST}:{PORT}")
    # 先拉起内置 broker（若 1883 已被占用则直接复用）
    try:
        from mqtt_broker import broker as mqtt_broker
        if not mqtt_broker.start():
            print("[BROKER] 未启动：", mqtt_broker.error)
    except Exception as e:
        print("[BROKER] 未启动：", e)
    if devlink.start():
        print("[MQTT] 设备通道启动，服务器 %s:%s" %
              (devlink.status()["host"], devlink.status()["port"]))
    else:
        print("[MQTT] 未启动：", devlink.last_error)
    # use_reloader=False：避免 debug 模式双进程各建一个 MQTT 连接
    app.run(host=HOST, port=PORT, debug=True, use_reloader=False)
