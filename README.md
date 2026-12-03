# 刺儿头 WiFi 离线烧录器 · 开源资料

本仓库收录两部分开源内容：

| 目录 | 内容 |
| --- | --- |
| [3dprint/](3dprint/) | 3D 打印机控制：用 Bambu Lab A1 的 X/Y 轴做机械手，规划路径，配合烧录器自动烧录多块板（Python / Flask / MQTT） |
| [manual/](manual/) | 使用手册（静态 HTML，浏览器打开 `manual/index.html` 即可阅读），含硬件、联网、网页管理、ESP/ARM/STM8 烧录、MQTT 控制、3D 打印机自动烧录、FAQ 等 13 章 |

## 视频教程

* [刺头配网教程](https://www.bilibili.com/video/BV1Hvy6z2EJh/)
* [刺头烧录器上传烧录教程](https://www.bilibili.com/video/BV1z6y6zVE6r/)

## 说明

* 烧录器**设备端固件不在本仓库公开**（其中包含固件防克隆的加密方法与算法）。
* 3dprint 程序中的打印机 IP、访问码、序列号、MQTT 账号均已移除，使用前请按
  [3dprint/README.md](3dprint/README.md) 自行配置。

## 许可证

本项目采用 [Apache License 2.0](LICENSE)。
