# 3D 打印机控制 / 自动烧录路径规划

用拓竹 Bambu Lab A1 的 X/Y 轴做"机械手"，配合刺儿头烧录器实现多块目标板的自动烧录。
本目录是电脑端的路径规划与控制程序（Flask 网页 + MQTT）。

## 组成

| 文件 | 说明 |
| --- | --- |
| `planner_app.py` | 主程序：网页端路径规划、打印机控制、烧录器设备通道 |
| `mqtt_broker.py` | 内置 MQTT broker（amqtt），供烧录器与主程序共用，监听 `0.0.0.0:1883` |
| `ailinktest.py` | 打印机局域网 MQTT 连通性 / G-code 下发测试 |
| `dump_status.py` | 抓取打印机完整状态并存为 `dump.json` |
| `motion_probe.py` `move_probe.py` `position_probe.py` | 运动与位置探测脚本 |
| `job_push_test.py` | 向烧录器推送作业的测试脚本 |
| `_mqtt_probe.py` | broker 连通性探测 |
| `*.example.json` | 配置文件模板 |
| `file/3d1.mp4` | 网页内帮助视频 |

## 运行

```bash
pip install -r requirements.txt
python planner_app.py
```

浏览器打开 <http://127.0.0.1:5000>。

## 配置

所有私有参数都不在代码里，首次使用请自行填写：

1. **打印机**：在网页的打印机设置里填写 IP、LAN 访问码、序列号（打印机屏幕「网络」页可查看访问码），
   会保存为 `printer_config.json`（模板：`printer_config.example.json`）。
   打印机需开启「LAN 模式」，通信走 8883 端口 + TLS，用户名固定 `bblp`。
2. **烧录器通道（MQTT）**：在网页的 MQTT 设置里填写 broker 地址、用户名、密码，
   会保存为 `mqtt_config.json`（模板：`mqtt_config.example.json`）。
   烧录器端的 MQTT 参数在设备网页里配置，需与此处一致。
3. **内置 broker 的账号**：首次运行没有 `mqtt_passwd` 时 broker 不会启动。
   在网页 MQTT 设置里保存用户名/密码会自动生成；也可手动生成：

   ```bash
   python -c "from mqtt_broker import write_password; write_password('your_user', 'your_password')"
   ```

   若 1883 端口已有其他 broker（如 mosquitto），程序会直接复用，不需要 `mqtt_passwd`。

以上本机配置文件（`printer_config.json`、`mqtt_config.json`、`mqtt_passwd`、`mqtt_devices.json`、`dump.json`）
已在 `.gitignore` 中排除，**请勿提交**。

## 通信约定

* 设备上行：`pgm/s`（所有设备共用）
* 设备下行：`pgm/c/<设备ID>`，广播用 `pgm/c/all`
* 命令与回包格式见 [../manual/10-mqtt.html](../manual/10-mqtt.html)

## 安全提示

内置 broker 监听 `0.0.0.0`，仅限可信局域网使用，务必设置强密码；不要把 1883 端口映射到公网。
