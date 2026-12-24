# -*- coding: utf-8 -*-
"""unittest 自动化测试套件：覆盖批量导入、realName 漏写回归、幂等与授权边界。"""
import csv
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'src'))
from platform_sim import MockPlatformServer, ImportAuthWorkflow  # noqa: E402


def make_rows(n, prefix='qj', school='QJ', start=1):
    return [{'username': '%s%04d' % (prefix, i), 'realName': '学生%04d' % i,
             'school_code': school, 'password': 'Init@12345'}
            for i in range(start, start + n)]


class TestImportWorkflow(unittest.TestCase):
    def test_01_batch_api_reproduces_realname_defect(self):
        """复现根因：批量接口返回 3 人创建成功，但 realName 全为空——只看返回码必然误判。"""
        srv = MockPlatformServer(batch_drops_realname=True)
        res = srv.batch_create_users(make_rows(3))
        self.assertEqual(len(res['created']), 3)
        self.assertEqual(len(res['failed']), 0)
        for u in res['created']:
            self.assertEqual(srv.get_user(u)['realName'], '')

    def test_02_workflow_355_users_repair_and_verify(self):
        """还原 355 人单批次：发现 355 人姓名缺失 → 逐人补写并回读 → 最终失败 0、已存在 0。"""
        srv = MockPlatformServer(batch_drops_realname=True)
        wf = ImportAuthWorkflow(srv)
        res = wf.run_batch_import(make_rows(355, prefix='xp', school='XP'))
        s = res['summary']
        self.assertEqual(s['input_total'], 355)
        self.assertEqual(s['created_count'], 355)
        self.assertEqual(s['existed_count'], 0)
        self.assertEqual(s['server_failed_count'], 0)
        self.assertEqual(s['realname_mismatch_detected'], 355)
        self.assertEqual(s['realname_repaired_count'], 355)
        self.assertEqual(s['final_verified_count'], 355)
        self.assertTrue(s['all_passed'])
        self.assertEqual(srv.user_count(), 355)
        # 验证确实调用了补写接口 355 次，而不是直接改内部字典作弊
        self.assertEqual(srv.api_calls['update_user_realname'], 355)

    def test_03_normal_api_skips_unnecessary_repair(self):
        """接口正常（不漏写姓名）时，回读一次通过，不多发补写请求。"""
        srv = MockPlatformServer(batch_drops_realname=False)
        wf = ImportAuthWorkflow(srv)
        res = wf.run_batch_import(make_rows(50))
        self.assertEqual(res['summary']['realname_mismatch_detected'], 0)
        self.assertEqual(res['summary']['realname_repaired_count'], 0)
        self.assertEqual(srv.api_calls['update_user_realname'], 0)
        self.assertTrue(res['summary']['all_passed'])

    def test_04_rerun_idempotent_and_no_overwrite(self):
        """重复导入同一批数据：第二次全部“已存在”，不重复建号，也不覆盖已修正的姓名。"""
        srv = MockPlatformServer(batch_drops_realname=False)
        wf = ImportAuthWorkflow(srv)
        rows = make_rows(20)
        wf.run_batch_import(rows)
        srv.update_user_realname(rows[0]['username'], '人工更正姓名')
        res2 = wf.run_batch_import(rows)
        self.assertEqual(res2['summary']['created_count'], 0)
        self.assertEqual(res2['summary']['existed_count'], 20)
        self.assertEqual(srv.user_count(), 20)
        self.assertEqual(srv.get_user(rows[0]['username'])['realName'], '人工更正姓名')
        self.assertEqual(res2['summary']['existed_name_diff_count'], 1)
        self.assertTrue(res2['summary']['all_passed'])

    def test_05_whitespace_trimmed(self):
        srv = MockPlatformServer(batch_drops_realname=False)
        wf = ImportAuthWorkflow(srv)
        raw = [{'username': '  qj1001 ', 'realName': '  张三  ', 'school_code': ' QJ ', 'password': '12345678'}]
        res = wf.run_batch_import(raw)
        self.assertEqual(res['summary']['created_count'], 1)
        self.assertEqual(srv.get_user('qj1001')['realName'], '张三')

    def test_06_in_batch_duplicate_kept_once(self):
        srv = MockPlatformServer(batch_drops_realname=False)
        wf = ImportAuthWorkflow(srv)
        raw = make_rows(2)
        raw.append(dict(raw[0], realName='重复行不同名'))
        res = wf.run_batch_import(raw)
        self.assertEqual(res['summary']['input_total'], 3)
        self.assertEqual(res['summary']['valid_total'], 2)
        self.assertEqual(res['summary']['in_batch_dup_skipped'], 1)
        self.assertEqual(res['summary']['created_count'], 2)
        self.assertEqual(srv.get_user('qj0001')['realName'], '学生0001')

    def test_07_client_invalid_rows_isolated(self):
        srv = MockPlatformServer(batch_drops_realname=False)
        wf = ImportAuthWorkflow(srv)
        raw = [
            {'username': '', 'realName': '张三', 'school_code': 'QJ'},
            {'username': 'qj 002', 'realName': '李四', 'school_code': 'QJ'},
            {'username': 'qj003', 'realName': '   ', 'school_code': 'QJ'},
            {'username': 'qj004', 'realName': '赵六', 'school_code': 'NO_SCHOOL'},
        ] + make_rows(5, prefix='ok')
        res = wf.run_batch_import(raw)
        self.assertEqual(res['summary']['client_invalid_count'], 4)
        self.assertEqual(res['summary']['created_count'], 5)
        self.assertEqual(len(res['client_invalid']), 4)
        for item in res['client_invalid']:
            self.assertTrue(item['reason'])

    def test_08_server_password_rejection_not_hidden(self):
        """弱密码在客户端非空校验通过，但服务端拒绝（<6位）——台账必须如实记失败，all_passed=False。"""
        srv = MockPlatformServer(batch_drops_realname=False)
        wf = ImportAuthWorkflow(srv)
        raw = make_rows(3)
        raw[1]['password'] = '123'
        res = wf.run_batch_import(raw)
        self.assertEqual(res['summary']['server_failed_count'], 1)
        self.assertEqual(res['summary']['created_count'], 2)
        self.assertFalse(res['summary']['all_passed'])

    def test_09_ledger_reconciliation_identity(self):
        """混合脏数据下，输入总数与清洗/跳过、有效数与新建/已存在/失败的恒等式成立。"""
        srv = MockPlatformServer(batch_drops_realname=True)
        wf = ImportAuthWorkflow(srv)
        raw = make_rows(10)
        raw += make_rows(2, start=100, school='DL')  # 不同前缀？同前缀不同 start 不冲突
        raw.append(dict(raw[0]))  # 文件内重复
        raw.append({'username': '', 'realName': '空账号', 'school_code': 'QJ'})  # 无效
        raw.append(dict(make_rows(1, start=999)[0], password='1'))  # 服务端拒收
        res = wf.run_batch_import(raw)
        s = res['summary']
        self.assertEqual(s['input_total'], s['valid_total'] + s['client_invalid_count'] + s['in_batch_dup_skipped'])
        self.assertEqual(s['valid_total'], s['created_count'] + s['existed_count'] + s['server_failed_count'])

    def test_10_get_user_returns_copy(self):
        srv = MockPlatformServer(batch_drops_realname=False)
        srv.batch_create_users(make_rows(1))
        u = srv.get_user('qj0001')
        u['realName'] = '外部篡改'
        self.assertEqual(srv.get_user('qj0001')['realName'], '学生0001')

    def test_11_export_ledger_csv_utf8_bom(self):
        srv = MockPlatformServer(batch_drops_realname=True)
        wf = ImportAuthWorkflow(srv)
        res = wf.run_batch_import(make_rows(5) + [{'username': 'bad id', 'realName': '坏', 'school_code': 'QJ'}])
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, 'ledger.csv')
            wf.export_ledger_csv(res, p)
            with open(p, encoding='utf-8-sig', newline='') as f:
                rows = list(csv.reader(f))
            self.assertEqual(rows[0], ['账号', '学校编码', '姓名', '处理结果'])
            self.assertEqual(len(rows), 1 + 5 + 1)


class TestAuthorizationWorkflow(unittest.TestCase):
    def setUp(self):
        self.srv = MockPlatformServer()
        self.wf = ImportAuthWorkflow(self.srv)

    def test_12_authorize_80_sets_readback_count_and_names(self):
        ids = ['KS%03d' % i for i in range(1, 81)]
        rep = self.wf.authorize_and_verify('QJ', ids)
        self.assertEqual(rep['before_count'], 0)
        self.assertEqual(rep['after_count'], 80)
        self.assertTrue(rep['ok'])
        self.assertEqual(len(self.srv.visible_exam_sets('QJ')), 80)
        self.assertTrue(all(s['name'] for s in self.srv.visible_exam_sets('QJ')))

    def test_13_over_80_rejected_atomically(self):
        first = ['KS%03d' % i for i in range(1, 81)]
        self.srv.authorize_exam_sets('QJ', first)
        more = ['KS%03d' % i for i in range(78, 84)]  # 其中 78-80 已存在，81-83 新增，可见会到 83
        with self.assertRaises(ValueError):
            self.srv.authorize_exam_sets('QJ', more)
        # 原子性：超限时一条新试卷也不应被部分写入
        self.assertEqual(len(self.srv.visible_exam_ids('QJ')), 80)
        self.assertNotIn('KS081', self.srv.visible_exam_ids('QJ'))

    def test_14_duplicate_ids_deduped(self):
        rep = self.wf.authorize_and_verify('XP', ['KS001', 'KS001', 'KS002'])
        self.assertEqual(rep['after_count'], 2)
        self.assertTrue(rep['ok'])

    def test_15_unknown_set_id_no_partial_write(self):
        self.srv.authorize_exam_sets('DL', ['KS001'])
        with self.assertRaises(ValueError):
            self.srv.authorize_exam_sets('DL', ['KS002', 'NOT_EXIST'])
        self.assertEqual(self.srv.visible_exam_ids('DL'), {'KS001'})

    def test_16_permission_inheritance_reduces_repetitive_grants(self):
        """给滇东分组一次授 30 套，曲靖和个旧两个下级学校自动可见，校外的新平不受影响。"""
        ids = ['KS%03d' % i for i in range(1, 31)]
        rep = self.wf.authorize_and_verify('YN_EAST', ids, inherit_to_children=True)
        self.assertTrue(rep['ok'])
        self.assertTrue(rep['child_inherit_ok'])
        self.assertEqual(self.srv.visible_exam_ids('QJ'), set(ids))
        self.assertEqual(self.srv.visible_exam_ids('GJ'), set(ids))
        self.assertEqual(self.srv.visible_exam_ids('XP'), set())
        # 下级学校自己的直接授权仍为 0，来源清晰可解释
        self.assertEqual(len(self.srv.direct_auth['QJ']), 0)

    def test_17_inherited_and_direct_union_revoke_safe(self):
        """继承与直接授权重叠时自动去重；取消分组继承后，学校自身直接授权一套不丢。"""
        direct_ids = {'KS%03d' % i for i in range(1, 11)}       # 1~10
        group_ids = {'KS%03d' % i for i in range(5, 35)}        # 5~34，重叠 4 套
        self.srv.authorize_exam_sets('QJ', direct_ids)
        self.srv.authorize_exam_sets('YN_EAST', group_ids, inherit_to_children=True)
        self.assertEqual(len(self.srv.visible_exam_ids('QJ')), 34)  # 1~34 去重共 34 套
        # 把分组继承清空（mode='replace' 且 set_ids 为空）
        self.srv.authorize_exam_sets('YN_EAST', [], inherit_to_children=False, mode='replace')
        self.assertEqual(self.srv.visible_exam_ids('QJ'), direct_ids)

    def test_18_inherited_sets_count_toward_80_cap(self):
        """分组已继承 75 套时，学校再加 10 套直接授权会到 85 套，必须拒绝且不影响原有直接授权。"""
        self.srv.authorize_exam_sets('YN_EAST', ['KS%03d' % i for i in range(1, 76)], inherit_to_children=True)
        self.srv.authorize_exam_sets('QJ', ['KS%03d' % i for i in range(71, 75)])  # 先给 QJ 4 套（都在75内重叠？不重叠）-> 4 套
        # QJ 直接授权 71~74 与继承重叠，再申请 76~85（10 套）-> 75 + 10 = 85 > 80
        with self.assertRaises(ValueError):
            self.srv.authorize_exam_sets('QJ', ['KS%03d' % i for i in range(76, 86)])
        self.assertEqual(len(self.srv.direct_auth['QJ']), 4)
        self.assertEqual(len(self.srv.visible_exam_ids('QJ')), 75)


if __name__ == '__main__':
    unittest.main(verbosity=2)
