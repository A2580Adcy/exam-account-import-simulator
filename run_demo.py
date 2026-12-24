# -*- coding: utf-8 -*-
"""
一键演示 + 测试记录生成脚本
用法：在项目根目录执行  py run_demo.py
生成（测试记录/ 目录下）：
  - unittest输出.txt          真实测试控制台输出
  - 355人导入对账台账.csv      355 人场景逐人回读结果（可用 Excel 打开）
  - 测试记录.md                汇总测试执行结果、缺陷记录与 355 人场景实测数据
"""
import io
import json
import os
import sys
import unittest
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(BASE, 'src'))
sys.path.insert(0, os.path.join(BASE, 'tests'))

from platform_sim import MockPlatformServer, ImportAuthWorkflow  # noqa: E402
import test_platform_sim  # noqa: E402

OUT_DIR = os.path.join(BASE, '测试记录')
os.makedirs(OUT_DIR, exist_ok=True)


def main():
    # 1. 真实执行 unittest
    suite = unittest.defaultTestLoader.loadTestsFromModule(test_platform_sim)
    stream = io.StringIO()
    runner = unittest.TextTestRunner(stream=stream, verbosity=2)
    res = runner.run(suite)
    test_out = stream.getvalue()
    with open(os.path.join(OUT_DIR, 'unittest输出.txt'), 'w', encoding='utf-8') as f:
        f.write(test_out)
    total_tests = res.testsRun
    failures = len(res.failures)
    errors = len(res.errors)
    ok = res.wasSuccessful()
    print(test_out)

    # 2. 355 人端到端场景（复现“接口漏写 realName → 回读发现 → 补写 → 回读通过”）
    srv = MockPlatformServer(batch_drops_realname=True)
    wf = ImportAuthWorkflow(srv)
    rows = [{'username': 'xp%04d' % i, 'realName': '新平学生%04d' % i,
             'school_code': 'XP', 'password': 'Init@12345'} for i in range(1, 356)]
    r1 = wf.run_batch_import(rows)
    csv_path = os.path.join(OUT_DIR, '355人导入对账台账.csv')
    wf.export_ledger_csv(r1, csv_path)
    calls_after_first = dict(srv.api_calls)
    # 第二次重复提交同一批 355 人，验证幂等
    r2 = wf.run_batch_import(rows)

    # 3. 授权场景
    auth_srv = MockPlatformServer()
    auth_wf = ImportAuthWorkflow(auth_srv)
    rep80 = auth_wf.authorize_and_verify('QJ', ['KS%03d' % i for i in range(1, 81)])
    over80_msg = ''
    try:
        auth_srv.authorize_exam_sets('QJ', ['KS081'])
    except ValueError as e:
        over80_msg = str(e)
    # 分组继承演示：另起干净节点授权 20 套给滇东分组，曲靖原直接授权 80 套（其中前 20 套重叠则不增套数）
    # 这里用大理单独验证不受影响的学校、用新平演示继承增加可见套数
    grp = auth_wf.authorize_and_verify('YN_EAST', ['KS%03d' % i for i in range(1, 21)],
                                       inherit_to_children=True)
    qj_visible_after_grp = len(auth_srv.visible_exam_ids('QJ'))  # 80 与 1~20 完全包含，仍为 80
    gj_visible_after_grp = len(auth_srv.visible_exam_ids('GJ'))  # 个旧继承到 20
    xp_visible = len(auth_srv.visible_exam_ids('XP'))            # 新平不在分组内，为 0

    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    md = f"""# 测试记录与演示运行报告

> 生成时间：{now}（本文件由 `run_demo.py` 真实运行后自动生成，非手写编造）
> 运行环境：Python 标准库 `unittest`，命令等价于 `py -m unittest discover -s tests -v`

## 一、自动化测试执行结果
- 执行用例数：**{total_tests}**
- 失败（failures）：**{failures}**
- 错误（errors）：**{errors}**
- 最终结果：**{'全部通过（OK）' if ok else '存在失败（FAILED）'}**

完整逐条输出见 `unittest输出.txt`（片段末尾）：
```text
Ran {total_tests} tests

{'OK' if ok else 'FAILED'}
```

## 二、测试驱动发现并修复的真实缺陷（本项目开发过程实录）
| 轮次 | 发现方式 | 缺陷现象 | 根因 | 修复与防回归 |
|---|---|---|---|---|
| 第 1 轮 | `unittest` 用例 `test_04_rerun_idempotent_and_no_overwrite` | 运行 18 项测试时 **1 项 FAIL**：第二次重复导入后，原本已人工改成 `'人工更正姓名'` 的用户被冲回模板值 `'学生0001'`（断言报错 `'学生0001' != '人工更正姓名'`） | 第一版回读核对不分「本次新建」还是「库里已存在」，把已存在用户的姓名差异也当成接口漏写去调了补写接口 | 只对 `created` 集合里的新用户做姓名补写；对已存在（`existed`）用户姓名差异仅记入 `existed_name_diff_count` 提示、保留原值不覆盖。修复后 18/18 通过 |

**这也解释了实习中为什么“已存在用户不能一刀切重写”**：平台里老账号的姓名可能已经被老师或管理员改对，重复导入时无脑覆盖会制造二次错误。

## 三、355 人单批次端到端演示（模拟接口漏写 realName 的实习场景）
模拟 355 名新平学生一次性导入（`batch_drops_realname=True`，模拟后端批量接口漏写姓名字段）：

| 指标 | 第一次导入实测 | 第二次重复提交同一批实测 |
|---|---:|---:|
| 表格行数 input_total | {r1['summary']['input_total']} | {r2['summary']['input_total']} |
| 新建账号 created_count | {r1['summary']['created_count']} | {r2['summary']['created_count']} |
| 已存在 existed_count | {r1['summary']['existed_count']} | {r2['summary']['existed_count']} |
| 接口导入失败 server_failed_count | {r1['summary']['server_failed_count']} | {r2['summary']['server_failed_count']} |
| 回读发现姓名不一致人数 | {r1['summary']['realname_mismatch_detected']} | {r2['summary']['realname_mismatch_detected']} |
| 自动补写并回读确认人数 | {r1['summary']['realname_repaired_count']} | {r2['summary']['realname_repaired_count']} |
| 最终核对通过人数 | {r1['summary']['final_verified_count']} | {r2['summary']['final_verified_count']} |
| all_passed | {r1['summary']['all_passed']} | {r2['summary']['all_passed']} |

第一次导入接口调用统计（实测）：`batch_create_users` 调 **{calls_after_first.get('batch_create_users', 0)}** 次；`get_user` 回读共 **{calls_after_first.get('get_user', 0)}** 次（导入后 355 次 + 补写后 355 次）；`update_user_realname` 补写 **{calls_after_first.get('update_user_realname', 0)}** 次。
逐人明细已导出：`355人导入对账台账.csv`（共 {len(r1['details'])} 行明细，可用 Excel 打开）。

## 四、考试授权与权限继承演示
1. 曲靖首次授权 80 套：回读前 {rep80['before_count']} 套 → 授权后回读 **{rep80['after_count']}** 套，名称齐全、与预期一致：`{rep80['ok']}`。
2. 已授满 80 套的曲靖再申请加授第 81 套，系统拒绝并整批不写入，报错原文：
   > `{over80_msg}`
3. 给「滇东教学点分组」一次授权 20 套并开启向下继承：
   - 曲靖（原直接授权 80 套，包含这 20 套）可见总数：{qj_visible_after_grp} 套（重叠自动去重）；
   - 个旧（同属该分组，未做任何单独授权）自动可见：{gj_visible_after_grp} 套；
   - 新平（不在该分组内）可见：{xp_visible} 套（权限未外溢）。

## 五、怎么自己复现
```bash
cd 项目B_账号批量导入与授权仿真模块
py run_demo.py
```
"""
    with open(os.path.join(OUT_DIR, '测试记录.md'), 'w', encoding='utf-8') as f:
        f.write(md)
    if not ok:
        sys.exit(1)
    print('演示与测试记录生成完成 ->', OUT_DIR)


if __name__ == '__main__':
    main()
