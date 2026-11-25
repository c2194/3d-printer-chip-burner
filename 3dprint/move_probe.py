# -*- coding: utf-8 -*-
"""
验证：移动过程中 home_flag 是否变化？
结论用于判断 home_flag 能否作为「到位」依据。

流程：基线 -> 移到 (0,0,20) -> 移到 (100,100,100)，全程打印 home_flag
"""
import sys
import time

sys.path.insert(0, r"d:\2026\Programmer\programmeresp32\3dprint")
import planner_app as pa   # noqa: E402

b = pa.bambu
if not b.ensure():
    print("连接失败:", b.last_error)
    sys.exit(1)

time.sleep(2.5)          # 等 pushall 回来


def show(tag):
    s = b.snapshot()
    bits = "".join("1" if v else "0" for v in s["homing"])
    print("%-9s flag=%-12d homing=%s  state=%s" % (
        tag, s["home_flag"], bits, s["gcode_state"]))
    return s


print("=" * 66)
show("BEFORE")

print("-" * 66)
print("STEP 1  移到 (0, 0, 20)")
print("send_ok =", b.send_gcode("G90\nG1 Z20 F600\nG1 X0 Y0 F6000"))
for i in range(8):
    time.sleep(1.2)
    show("t=%4.1fs" % ((i + 1) * 1.2))

print("-" * 66)
print("STEP 2  移到 (100, 100, 100)")
print("send_ok =", b.send_gcode("G1 Z100 F600\nG1 X100 Y100 F6000"))
for i in range(18):
    time.sleep(1.2)
    show("t=%4.1fs" % ((i + 1) * 1.2))

print("=" * 66)
show("AFTER")
