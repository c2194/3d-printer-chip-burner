# -*- coding: utf-8 -*-
"""轻量 MQTT broker（amqtt），供 ESP32 设备和 planner_app 共用。

- 监听 0.0.0.0:1883
- 用户名/密码来自 mqtt_passwd（与 mqtt_config.json 对应）
- 客户端连接/断开、设备上线都会打印日志

单独运行：
    python mqtt_broker.py

由 planner_app.py 自动启动：
    from mqtt_broker import broker
    broker.start()
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import threading
import time

from amqtt.broker import Broker
from amqtt.plugins.base import BasePlugin

HERE = os.path.dirname(os.path.abspath(__file__))
PASSWD_PATH = os.path.join(HERE, "mqtt_passwd")
BIND = "0.0.0.0:1883"


def log(text):
    print("%s [BROKER] %s" % (time.strftime("%H:%M:%S"), text), flush=True)


class ConnectionLogPlugin(BasePlugin):
    """把客户端连接/断开事件打印到控制台。"""

    async def on_broker_client_connected(self, *, client_id=None,
                                         client_session=None, **kwargs):
        user = getattr(client_session, "username", None) or "-"
        addr = getattr(client_session, "remote_address", None) or "?"
        port = getattr(client_session, "remote_port", None)
        log("客户端连接 ID=%s 用户=%s 来自=%s:%s" % (client_id, user, addr, port))

    async def on_broker_client_disconnected(self, *, client_id=None,
                                            client_session=None, **kwargs):
        log("客户端断开 ID=%s" % (client_id,))


def write_password(username, password, path=PASSWD_PATH):
    """写入 amqtt FileAuthPlugin 的单用户密码文件（Argon2）。"""
    from pwdlib import PasswordHash

    hashed = PasswordHash.recommended().hash(password)
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("%s:%s\n" % (username, hashed))
    os.replace(tmp, path)


def _port_open(host, port, timeout=0.3):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class BrokerThread:
    def __init__(self, bind=BIND, password_file=PASSWD_PATH):
        self.bind = bind
        self.password_file = password_file
        self._thread = None
        self._loop = None
        self._broker = None
        self._ready = threading.Event()
        self.error = ""
        self.external = False

    def start(self, timeout=5.0):
        logging.getLogger("amqtt").setLevel(logging.INFO)
        logging.getLogger("transitions").setLevel(logging.WARNING)

        if self._thread is not None and self._thread.is_alive():
            return True

        host, _, port = self.bind.rpartition(":")
        host = host or "127.0.0.1"
        try:
            port_num = int(port)
        except ValueError:
            self.error = "监听地址无效: %s" % (self.bind,)
            log(self.error)
            return False

        if _port_open("127.0.0.1", port_num):
            self.external = True
            log("%s 已被占用，使用现有 broker" % self.bind)
            return True

        if not os.path.exists(self.password_file):
            self.error = "缺少密码文件 %s" % self.password_file
            log(self.error)
            return False

        self._thread = threading.Thread(target=self._run, name="mqtt-broker", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            self.error = "启动超时"
            log(self.error)
            return False
        if self.error:
            return False
        log("已启动 %s（认证文件 %s）" % (self.bind, self.password_file))
        return True

    def _run(self):
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)

        async def boot():
            try:
                cfg = {
                    "listeners": {
                        "default": {"type": "tcp", "bind": self.bind},
                    },
                    "plugins": {
                        "amqtt.plugins.authentication.FileAuthPlugin": {
                            "password_file": self.password_file,
                        },
                        "mqtt_broker.ConnectionLogPlugin": {},
                    },
                }
                # Broker 必须在运行中的事件循环里创建
                self._broker = Broker(cfg)
                await self._broker.start()
                self._ready.set()
            except Exception as e:
                self.error = "%s: %s" % (type(e).__name__, e)
                log("启动失败：" + self.error)
                self._ready.set()

        asyncio.run_coroutine_threadsafe(boot(), loop)
        try:
            loop.run_forever()
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()

    def stop(self, timeout=3.0):
        if self._loop is None or self._broker is None:
            return
        try:
            fut = asyncio.run_coroutine_threadsafe(self._broker.shutdown(), self._loop)
            fut.result(timeout)
        except Exception:
            pass
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except Exception:
            pass
        if self._thread is not None:
            self._thread.join(timeout)

    def restart(self):
        self.stop()
        self._thread = None
        self._loop = None
        self._broker = None
        self._ready.clear()
        self.error = ""
        self.external = False
        return self.start()


broker = BrokerThread()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("amqtt").setLevel(logging.INFO)
    if not broker.start():
        raise SystemExit(1)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        broker.stop()
