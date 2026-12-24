# -*- coding: utf-8 -*-
"""
账号批量导入与考试授权仿真模块（纯 Python 标准库）

背景（来自实习真实场景抽象，非公司线上代码）：
实习中为曲靖、新平、大理、个旧、南涧等学校导入考试账号、按校授权试卷时遇到两类问题：
1) 批量导入接口返回“创建成功”，但回读用户详情发现 realName 没有被写入（接口漏写姓名字段）；
   单批 355 人规模下，只看返回码会误以为全部成功，导致学生登录后姓名空白。
2) 按校授权考试试卷（单校最多 80 套）时，容易出现重复授权、多授漏授、权限来源说不清。

本模块把后端接口与业务流程分开：
- MockPlatformServer：模拟服务端（含可开关的“批量接口漏写 realName”缺陷、单用户更新接口、
  学校/分组层级、按校直接授权与分组继承授权、授权上限原子校验）。
- ImportAuthWorkflow：模拟运营/实施人员写的处理脚本（模板清洗 → 批量导入 → 回读核对姓名 →
  调单用户接口补写 → 再回读确认 → 导出对账台账；授权前快照 → 执行授权 → 授权后回查套数与名称）。

运行测试与演示见 README.md。
"""
import csv
from collections import Counter, defaultdict


class MockPlatformServer:
    """模拟平台后端：只用字典和集合存状态，通过公开方法模拟 HTTP 接口调用。"""

    MAX_SETS_PER_SCHOOL = 80

    def __init__(self, catalog_size=120, batch_drops_realname=True):
        # 学校/分组层级：code -> {'name': ..., 'parent': 上级code 或 None}
        self.schools = {
            'YN_EAST': {'name': '滇东教学点分组', 'parent': None},
            'QJ': {'name': '曲靖', 'parent': 'YN_EAST'},
            'GJ': {'name': '个旧', 'parent': 'YN_EAST'},
            'XP': {'name': '新平', 'parent': None},
            'DL': {'name': '大理', 'parent': None},
            'NJ': {'name': '南涧', 'parent': None},
        }
        # 模拟试卷库：KS001 ~ KScatalog_size
        self.catalog = {'KS%03d' % i: '职教高考模拟试卷第%03d套' % i
                        for i in range(1, catalog_size + 1)}
        # batch_drops_realname=True 用于复现实习中“接口漏写 realName”的缺陷
        self.batch_drops_realname = batch_drops_realname
        self.users = {}                       # username -> 用户字典
        self.direct_auth = defaultdict(set)   # 学校直接授权的试卷 ID
        self.inherit_auth = defaultdict(set)  # 该节点向下继承共享的试卷 ID
        self.api_calls = Counter()            # 记录各接口调用次数（用来证明没有偷懒绕过接口）

    # ---------- 用户相关模拟接口 ----------
    def batch_create_users(self, rows):
        """模拟批量创建接口：返回 created / existed / failed。
        注意：当 batch_drops_realname=True 时，接口故意把 realName 写成空字符串，
        但返回值里依然把它算进 created（复现“返回成功但字段漏写”）。"""
        self.api_calls['batch_create_users'] += 1
        created, existed, failed = [], [], []
        for row in rows:
            uname = row['username']
            if uname in self.users:
                # 已存在只跳过，不覆盖旧资料（避免重复导入把人工改过的姓名冲掉）
                existed.append(uname)
                continue
            if len(row['password']) < 6:
                failed.append({'username': uname, 'reason': '密码长度少于6位'})
                continue
            real_name = '' if self.batch_drops_realname else row['realName']
            self.users[uname] = {
                'username': uname,
                'password': row['password'],
                'realName': real_name,
                'school_code': row['school_code'],
            }
            created.append(uname)
        return {'created': created, 'existed': existed, 'failed': failed}

    def get_user(self, username):
        """模拟查询单个用户接口：返回副本，外部改返回值不会偷偷改到服务端状态。"""
        self.api_calls['get_user'] += 1
        u = self.users.get(username)
        return dict(u) if u is not None else None

    def update_user_realname(self, username, real_name):
        """模拟单用户更新接口（实习中就是靠它逐人补写姓名）。"""
        self.api_calls['update_user_realname'] += 1
        if username not in self.users:
            raise KeyError('用户不存在: %s' % username)
        if not real_name:
            raise ValueError('姓名不能为空')
        self.users[username]['realName'] = real_name
        return True

    def user_count(self):
        return len(self.users)

    # ---------- 考试授权模拟接口 ----------
    def _ancestors_and_self(self, code):
        chain = []
        cur = code
        while cur is not None:
            chain.append(cur)
            cur = self.schools[cur]['parent']
        return chain

    def _inherited_visible_ids(self, code):
        ids = set()
        # 只取祖先节点向下共享的集合；本节点自身的 inherit_auth 通过 _ancestors_and_self 计算时
        # 从父级开始取，避免把“给子级继承”和“本校直接可见”混为一谈
        cur = self.schools[code]['parent']
        while cur is not None:
            ids |= self.inherit_auth[cur]
            cur = self.schools[cur]['parent']
        return ids

    def visible_exam_ids(self, code):
        if code not in self.schools:
            raise KeyError('学校/分组不存在: %s' % code)
        return set(self.direct_auth[code]) | self._inherited_visible_ids(code)

    def visible_exam_sets(self, code):
        """回查可见试卷列表：返回排序后的 [{'id':..., 'name':...}]。"""
        ids = self.visible_exam_ids(code)
        return [{'id': sid, 'name': self.catalog[sid]} for sid in sorted(ids)]

    def authorize_exam_sets(self, code, set_ids, inherit_to_children=False, mode='merge'):
        """执行授权（先全部校验，再一次性写入，保证失败时“原子回滚/不产生半截数据”）。
        - mode='merge'：在原有直接授权基础上追加；mode='replace'：以本次列表替换直接授权。
        - 上限规则：目标学校最终可见（直接 ∪ 继承）去重后的套数不得超过 80。
        - 继承说明：inherit_to_children=True 时，把本次 set_ids 放到该节点的继承池，
          下属学校自动可见；下属学校自身的 direct_auth 不被改动。
        """
        self.api_calls['authorize_exam_sets'] += 1
        if code not in self.schools:
            raise ValueError('学校或分组编码不存在: %s' % code)
        req = set(set_ids)  # 用集合天然去重，避免同一套重复授权
        unknown = sorted(s for s in req if s not in self.catalog)
        if unknown:
            raise ValueError('试卷编号不存在（未做任何写入）: %s' % ', '.join(unknown))

        old_direct = set(self.direct_auth[code])
        new_direct = (old_direct | req) if mode == 'merge' else set(req)
        old_inherit = set(self.inherit_auth[code])
        new_inherit = set(req) if inherit_to_children else set()

        # 预演目标节点自身可见 + 每个受影响下级学校可见套数，任何一个超过 80 都整批拒绝
        affected = [code] if inherit_to_children else []
        if inherit_to_children:
            for sub in self.schools:
                if sub != code and code in self._ancestors_and_self(sub):
                    affected.append(sub)
        for target in [code] + affected:
            if target == code:
                # 目标节点本身可见 = 它的直接授权 + 来自上级的继承
                inherited_for_target = set()
                cur = self.schools[target]['parent']
                while cur is not None:
                    inherited_for_target |= (new_inherit if cur == code else self.inherit_auth[cur])
                    cur = self.schools[cur]['parent']
            else:
                # 下级节点可见 = 下级自身直接授权 + 来自各上级的继承（含本次修改的 code）
                inherited_for_target = set()
                cur = self.schools[target]['parent']
                while cur is not None:
                    inherited_for_target |= (new_inherit if cur == code else self.inherit_auth[cur])
                    cur = self.schools[cur]['parent']
            visible_count = len(new_direct if target == code else set(self.direct_auth[target]))
            visible_count = len((new_direct if target == code else set(self.direct_auth[target]))
                                | inherited_for_target)
            if visible_count > self.MAX_SETS_PER_SCHOOL:
                raise ValueError(
                    '单校可见试卷超过上限 %d 套（%s 预计 %d 套），整批未写入'
                    % (self.MAX_SETS_PER_SCHOOL, self.schools[target]['name'], visible_count)
                )

        # 所有校验通过后才真正落库
        self.direct_auth[code] = new_direct
        self.inherit_auth[code] = new_inherit
        return {'code': code, 'direct_count': len(new_direct),
                'inherit_count': len(new_inherit), 'visible_count': len(self.visible_exam_ids(code))}


class ImportAuthWorkflow:
    """实施/运营侧的导入与授权处理流程：清洗、调用接口、回读核对、补写修复、生成台账。"""

    def __init__(self, server):
        self.server = server

    def clean_template(self, raw_rows, default_password='Init@12345'):
        """清洗导入表格行。返回 (clean_rows, invalid_rows, in_batch_skipped)。
        文件内重复账号只保留第一次出现的记录，并单独记入 in_batch_skipped（不算接口失败）。"""
        clean, invalid, skipped_dup = [], [], []
        seen = set()
        for idx, r in enumerate(raw_rows, start=2):  # 第 1 行通常是表头，数据从第 2 行算起
            uname_raw = str(r.get('username', '') or '')
            uname = uname_raw.strip()
            real_name = str(r.get('realName', '') or '').strip()
            school = str(r.get('school_code', '') or '').strip()
            password = str(r.get('password', '') or default_password)

            reason = None
            if not uname:
                reason = '账号为空'
            elif any(ch.isspace() for ch in uname):
                reason = '账号内部含空格'
            elif not real_name:
                reason = '姓名为空'
            elif school not in self.server.schools:
                reason = '学校编码不存在: %s' % (school or '空')
            elif uname in seen:
                skipped_dup.append({'row_no': idx, 'username': uname, 'reason': '文件内账号重复，保留首条'})
                continue

            if reason:
                invalid.append({'row_no': idx, 'username': uname, 'reason': reason})
                continue

            seen.add(uname)
            clean.append({'username': uname, 'realName': real_name,
                          'school_code': school, 'password': password})
        return clean, invalid, skipped_dup

    def run_batch_import(self, raw_rows, default_password='Init@12345'):
        """完整闭环：清洗 -> 批量接口导入 -> 逐人回读 -> 对 realName 漏写的人补写并再回读 -> 台账。"""
        clean, invalid, skipped_dup = self.clean_template(raw_rows, default_password)
        if clean:
            api_res = self.server.batch_create_users(clean)
        else:
            api_res = {'created': [], 'existed': [], 'failed': []}

        expected_map = {c['username']: c for c in clean}
        created_set = set(api_res['created'])
        existed_set = set(api_res['existed'])
        # 对本次有效目标账号逐个回读：
        # - 本次新建账号：若姓名被接口漏写/写错，判定为接口缺陷，进入待补写名单；
        # - 库里已存在账号：只核对“确实存在、学校归属”，姓名若与模板不同只记入提示，
        #   绝不擅自补写覆盖（可能已被老师/管理员人工更正）。这是测试 test_04 抓出来后修正的规则。
        target_unames = [c['username'] for c in clean]
        missing_users, realname_bad, school_bad, existed_name_diff = [], [], [], []
        for uname in target_unames:
            u = self.server.get_user(uname)
            exp = expected_map[uname]
            if u is None:
                missing_users.append(uname)
                continue
            if uname in created_set and u['realName'] != exp['realName']:
                realname_bad.append(uname)
            elif uname in existed_set:
                if u['realName'] != exp['realName']:
                    existed_name_diff.append(uname)
                if u['school_code'] != exp['school_code']:
                    school_bad.append(uname)

        repaired, repair_failed = [], []
        for uname in realname_bad:
            try:
                self.server.update_user_realname(uname, expected_map[uname]['realName'])
                # 关键：补写后必须再回读一次，不能只看更新接口返回 True
                u2 = self.server.get_user(uname)
                if u2 is not None and u2['realName'] == expected_map[uname]['realName']:
                    repaired.append(uname)
                else:
                    repair_failed.append(uname)
            except (KeyError, ValueError):
                repair_failed.append(uname)

        unresolved = sorted(set(missing_users + repair_failed + school_bad))
        ledger = {
            'input_total': len(raw_rows),
            'valid_total': len(clean),
            'client_invalid_count': len(invalid),
            'in_batch_dup_skipped': len(skipped_dup),
            'created_count': len(api_res['created']),
            'existed_count': len(api_res['existed']),
            'server_failed_count': len(api_res['failed']),
            'realname_mismatch_detected': len(realname_bad),
            'realname_repaired_count': len(repaired),
            'realname_repair_failed_count': len(repair_failed),
            'existed_name_diff_count': len(existed_name_diff),
            'school_mismatch_count': len(school_bad),
            'final_verified_count': len(target_unames) - len(unresolved),
            'all_passed': len(unresolved) == 0 and len(api_res['failed']) == 0,
        }
        # 对账自检（恒等式不成立直接抛错，防台账算错）
        assert ledger['input_total'] == ledger['valid_total'] + ledger['client_invalid_count'] + ledger['in_batch_dup_skipped']
        assert ledger['valid_total'] == ledger['created_count'] + ledger['existed_count'] + ledger['server_failed_count']

        detail_rows = []
        for c in clean:
            uname = c['username']
            if uname in unresolved:
                status = '异常未闭环'
            elif uname in repaired:
                status = '补写姓名后通过'
            elif uname in api_res['existed']:
                status = '已存在-姓名与模板不同（保留原值未覆盖）' if uname in existed_name_diff else '已存在-核对通过'
            else:
                status = '新建-核对通过'
            detail_rows.append({'username': uname, 'school_code': c['school_code'],
                                'realName': c['realName'], 'status': status})
        return {'summary': ledger, 'details': detail_rows,
                'client_invalid': invalid, 'in_batch_skipped': skipped_dup,
                'server_failed': api_res['failed']}

    def authorize_and_verify(self, code, set_ids, inherit_to_children=False, mode='merge'):
        """授权前后快照对比：先记录套数与名称，授权后回查并核对预期差值。"""
        before_sets = self.server.visible_exam_sets(code)
        before_ids = {s['id'] for s in before_sets}
        req_ids = set(set_ids)
        if mode == 'merge':
            expected_after = before_ids | req_ids
        else:
            # replace 只替换直接授权；继承来的试卷仍然可见
            old_direct = set(self.server.direct_auth[code])
            inherited = self.server._inherited_visible_ids(code)
            expected_after = (before_ids - old_direct) | req_ids | (before_ids & inherited)

        self.server.authorize_exam_sets(code, set_ids, inherit_to_children, mode)
        after_sets = self.server.visible_exam_sets(code)
        after_ids = {s['id'] for s in after_sets}
        names_ok = all(bool(s['name'].strip()) for s in after_sets)

        # 若开启向下继承，同时回查下级学校可见性是否符合预期
        child_checks = []
        if inherit_to_children:
            for sub, info in sorted(self.server.schools.items()):
                chain = self.server._ancestors_and_self(sub)
                if sub != code and code in chain:
                    sub_ids = self.server.visible_exam_ids(sub)
                    child_checks.append({'school_code': sub, 'school_name': info['name'],
                                         'inherited_all_present': req_ids.issubset(sub_ids)})

        report = {
            'school_code': code,
            'before_count': len(before_ids),
            'after_count': len(after_ids),
            'added_count': len(after_ids - before_ids),
            'removed_count': len(before_ids - after_ids),
            'expected_match': after_ids == expected_after,
            'all_names_present': names_ok,
            'child_inherit_ok': all(c['inherited_all_present'] for c in child_checks),
            'added_names': [self.server.catalog[i] for i in sorted(after_ids - before_ids)][:5],
        }
        report['ok'] = (report['expected_match'] and names_ok and report['child_inherit_ok'])
        return report

    def export_ledger_csv(self, result, path):
        """把导入对账明细导出为 CSV（UTF-8 BOM，Excel 直接双击打开不乱码）。"""
        with open(path, 'w', encoding='utf-8-sig', newline='') as f:
            w = csv.writer(f)
            w.writerow(['账号', '学校编码', '姓名', '处理结果'])
            for row in result['details']:
                w.writerow([row['username'], row['school_code'], row['realName'], row['status']])
            for r in result['client_invalid']:
                w.writerow([r['username'], '', '', '未导入-模板校验拦截：' + r['reason']])
            for r in result['server_failed']:
                w.writerow([r['username'], '', '', '导入失败-接口拒绝：' + r['reason']])
        return path
