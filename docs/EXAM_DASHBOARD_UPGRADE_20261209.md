# xmuoj 考试看板升级设计（参考 py-exam Monitor）

> 2026-12-09 研究稿。**考试（Contest 528）结束后实施**。本文只做设计，不改线上代码。

## 1. 需求

老师在考生看板里要看 **考生 IP 地址等关键信息**（IP 是否变化、是否同 IP 多账号、是否在
校园网、最后活跃、进入/提交次数等），用于考试监考与异常排查。py-exam 已有成熟监控模块，
xmuoj 现有考试看板只有「名单人数/进入/提交/AC/平均分」，**完全没有 IP**。

## 2. py-exam Monitor 模块（已研究）

路径：`frontend/src/views/admin/Monitor.vue`（看板）+ `SessionDetail.vue`（单考生详情），
后端 `backend/app/routers/exams.py::monitor / live`、`routers/student.py::heartbeat / client_event`。

### 2.1 实时监控页（Monitor.vue）

- 刷新：监控数据 **5 秒**，预估分 **10 秒**。
- 统计卡：考生总数 / 在线答题 / 离线 / 未开始 / 已交卷 / 异常标记 / 评测队列。
- 筛选：学号、姓名、**IP** 关键字；机房、班级、教学班；点统计卡按状态过滤。
- 看板视图：
  - 题目热力图（作答人数、平均得分率，红→绿）；
  - 预估得分率分布直方图；
  - 考场座位图（`exam.settings.seat_map` = IP→机位；状态色、作答进度、预估分、异常/IP 变化描边）。
- 列表视图列：学号、姓名、班级、机房、状态、已答、最后活跃、机位、
  **IP（首次 / 当前，变化时橙字 `首次 → 当前`）**、**切屏次数**、**登录次数**、预估分、得分。
- 操作：详情、允许换机、延时、标记/取消异常、收卷、全部收卷、发布通知。
- 在线判定：**最近心跳 < 45 秒**为在线，否则离线。

### 2.2 数据来源

- `exam_sessions`：`first_ip`、`last_ip`、`login_count`、`focus_lost`、`flagged`、`note`、
  `started_at/deadline/submitted_at/submit_reason/extra_minutes`。
- 心跳（Redis `hb:{exam_id}`）：每 **15–20 秒**上报 `{t, q(当前题), n(已答), f(是否聚焦), ip}`。
- 事件（hash 链、append-only，含 IP + UA）：`blur/focus/visibility_hidden/visibility_visible/
  fullscreen_exit/paste/copy/offline/online`。
- 单考生详情页：开始/截止/交卷/延时/首次 IP/最近 IP/登录次数/切屏次数 + 操作记录（IP、UA）。
- 成绩 xlsx 导出：学号、姓名、班级、状态、总分、评分状态、交卷方式、交卷时间、**切屏次数、异常标记**、每题分。

## 3. xmuoj 现状

- 页面：`OnlineJudgeFE/src/pages/admin/views/contest/ExamDashboard.vue`
  （路由 `exam-dashboard`，比赛列表里的仪表盘按钮进入；**15 秒**自动刷新）。
- API：`contest/views/admin.py::ExamDashboardAPI`，`GET /api/admin/exam_dashboard?contest_id=`，
  权限 `ensure_created_by`（任课老师本人 / 超管）。
- 已有数据：
  - 名单学生（`contest.exam_users`，非空时只列名单）；
  - `ContestParticipation`：first/last_enter_time、**enter_count**、has_submission、计数；
  - `submission`：数量、AC 数、最后提交时间；**每条提交都有 `ip`**
    （`SessionRecordMiddleware` 每次请求刷新 `session["ip"]`，提交时写入，可信）；
  - OI/ACM rank：总分/AC。
- 现状列：学号、姓名、状态（未进入/已进入/已提交）、提交数、AC 数、总分、最后活动。
- **缺口**：无 IP、无进入次数/首次进入时间展示、无 IP 变化/同 IP 检测、无导出、无状态筛选、
  无在线状态/当前题/切屏（xmuoj 没有心跳）。

## 4. 升级方案

### Phase 1 —— 考试结束后即可做（不加表、不改判题，低风险）

**后端 `ExamDashboardAPI` 扩展**（仍分页，避免一次全量）：

1. 提交聚合（单次 SQL）：
   - `first_submit_time`、`last_submit_time`、`submission_count`、`accepted_count`；
   - 每条提交的 `ip`：按 user 取最早/最晚提交的 IP → `first_ip`、`last_ip`；
   - `distinct_ip_count`、`ip_changed = first_ip != last_ip`；
   - `ip_list`（去重，最多列 5 个）。
2. 进入信息：`first_enter_time`、`last_enter_time`、`enter_count`（现已查询但未下发）。
3. **同 IP 检测**：构建 IP→名单学生集合；下发 `shared_ip_with`（同 IP 的其他学号/姓名）
   和汇总 `shared_ip_pairs`。
4. **校内/校外标记（可选）**：在 `SysOptions` 加可配置 CIDR 列表（如厦大 `59.77.0.0/16`，
   需老师确认后启用，不写死），下发 `campus` 布尔值。
5. 汇总卡追加：`ip_changed_users`、`shared_ip_pairs`、`campus_users / off_campus_users`。
6. 搜索关键字支持 **IP**；增加 `status` 筛选参数；增加 `download=xlsx` 导出（同列 + 首次/最近 IP）。
7. 纯 Python 聚合对 59 人无所谓；若 458 人大名单，用 SQL/`values().distinct()` 聚合，避免 N+1。

**前端 `ExamDashboard.vue`**：

- 列：学号、姓名、状态、**首次 IP / 最近 IP（变化橙色 `a → b`）**、**IP 数**、
  **进入次数**、提交数、AC 数、总分、首次提交、最后活动；
- 搜索框支持 IP；状态卡片/下拉筛选；总分/最后活动可排序；
- 新增「IP 异常」侧栏：IP 变化、同 IP 多账号、校外 IP（若启用 CIDR）；
- 「导出 xlsx」按钮（直接调 `download=1`）；
- 刷新保持 15 秒（可改 10 秒）。

**验收**：用 Contest 528 数据核对——58 人单 IP；`36.249.176.18` 同时被
王子含/朱皓宇使用应出现在「同 IP」提示；搜索该 IP 能筛出两人；导出列完整。

### Phase 2 —— 可选，需迁移 + 前端心跳（与 py-exam 对齐）

1. **进入即记 IP**（迁移 `contest.0017`）：`ContestParticipation` 加
   `first_ip / last_ip / last_seen`；`mark_enter(user, contest, ip)` 在三处调用点传 `request.ip`。
   → 未提交的学生也有 IP。
2. **心跳**：新增 `POST /api/exam_heartbeat`（加入考试锁 `GENERAL_ALLOWED_PATHS`，仅本场名单用户），
   Redis hash `exam:hb:{contest_id}` 存 `{t, qid, focused, ip}`，TTL 120s；
   前端考试做题页每 20 秒上报当前题/聚焦状态。
3. **切屏事件**：`visibilitychange` 上报，Redis 计数 `exam:focus:{contest}:{user}`，看板显示次数。
4. **在线状态**：`now - t < 45s` 判在线（与 py-exam 一致）；显示当前题号。
5. **被拦访问计数（可选）**：考试锁拒绝时 Redis 计数，看板显示「尝试翻页 N 次」。
6. **座位图（可选）**：增加比赛级 `exam_seat_map`（IP→机位，或学号→机位），看板出座位图。
7. **单考生抽屉（可选）**：该生提交时间线（时间/题目/结果/得分/IP），后续可加 UA/事件。

> xmuoj 是 Django + Vue2 + iView，py-exam 是 FastAPI + Vue3 + Element Plus，
> **不复制 UI 代码**，只复用信息架构与数据口径。

## 5. 风险与口径

- **隐私**：IP 属于个人信息，仅考试创建者/超管可见（沿用 `ensure_created_by`）；导出文件同样受限。
- **误报**：校园 NAT、宿舍同路由会让多人同 IP，同 IP 只提示「疑似同网络」，不作作弊结论；
  IP 变化（首次 ≠ 最近）才是更强信号。
- **时区**：前端统一 `time.utcToLocal`；导出用 CST。
- **日志**：现有 `exam_audit` 日志（`/data/log/exam_audit.log`）当前只记录了 10 月测试数据，
  本次考试未配置 handler，**不能作为数据源**；Phase 2 计数要走 Redis/DB。

## 6. 本次考试实测数据（2026-12-09，Contest 528）

- 58 名提交者每人仅 1 个 IP（无 IP 变化）。
- 网段分布：`59.77.42`（22 人）、`59.77.43`（14 人）＝厦大校园网；`36.249.176`（12）、
  `112.48.20`（8）、`36.248.233`、`211.156.92`、`27.149.89` 各 1–12 人。
- 同 IP 一例：`36.249.176.18` → 王子含 `22920262203643`、朱皓宇 `22920262203774`（各 5 次提交）。

## 7. 实施记录（2026-12-09 晚，Phase 1 + 进入 IP **已上线**）

考试结束当晚实施。相对原方案多了 3 个改进：

1. **IP 口径改为「全部提交去重」**：下发 `ip_list` / `distinct_ip_count`，`ip_changed = distinct > 1`
   （能抓到 A→B→A；只比首次/最近会漏）。
2. **进入即记 IP**（迁移 `contest.0018`）：`ContestParticipation.first_ip / last_ip`；
   `mark_enter(user, contest, ip)` 在 3 个调用点（比赛详情 / 密码校验 / Access）传 `request.ip`。
   → **未提交的学生也有 IP / 最近进入时间**；从 12-16 的 c530–535 六场考试起生效。
3. **名单外提交复核**：528 有 **黄惠怡 / 卢奥一** 两人在名单外提交 5 条。原因是考试期间生效的还是
   v1.0（名单外不禁入），名单外禁入的 v1.1 到 18:0x 才上线 —— **不是系统 bug**，v1.1 已堵上；
   看板与导出单列复核（排除管理员账号）。
4. **同 IP 只在名单内检测**：528 实测 `36.249.176.18` → 王子含 9 次 / 朱皓宇 7 次。
   528 的校园网 59.77.x 基本一机一公网 IP，同 IP 是较强信号；仍标注「疑似同网络」。
5. **筛选/排序/导出**：状态筛选（未进入/已进入未提交/已提交/全部未提交/异常）、
   白名单排序（总分 / 最近活动 / 提交次数 / 学号 / 异常优先）、IP 关键字搜索；
   xlsx 导出整表（含「异常汇总」sheet：汇总 / IP 变化 / 同 IP / 名单外），时间统一 CST。
6. 隐私口径不变：`ensure_created_by`（任课老师/超管），导出同权限。

**验收**：

- `contest.tests_exam_dashboard` 单测 **10/10**；
- `build/render-check.js` **18/18**（新增「考试看板：IP/同 IP/筛选/导出」）；
- 528 真实数据：59 人名单、同 IP 1 对、名单外 5 条、导出 `exam-dashboard-528.xlsx`（11,985 B）；
- 空名单场（c530）返回 `roster_configured=false`，不报错；
- 部署：迁移 0018 已应用、后端已重启；三主题构建，**最终** admin index `1025936b…` /
  admin js `a95f7f33…` / admin css `e961af39…`；
  备份 `/app/dist/index.html.bak-examdash-20261209`、`/app/dist/admin/index.html.bak-examdash-20261209`。

Phase 2（心跳/在线/切屏/座位图）仍未做。

### 7.1 补充（同日）：看板「按总分」复用 OI 排名算法

老师反馈看板按总分排序没有处理同分。已改为与排名页**完全同一套**：

**总分↓ → 完成时间↑（累计最高分首次达到最终总分的时刻）→ 提交次数↑ → user_id↑**
（直接调用 `contest.rank_utils.compute_oi_finish_times`，无重复实现）。

- 行与导出新增 **完成时间(CST) / 用时(分钟)**；前端加「用时」列（悬停看完成时刻）。
- 「异常优先」排序在异常分组内同样使用该顺序；ACM 场仍按 AC 数。
- 单测 **12/12**（新增 2 条并列排序用例）；528 实测看板顺序与排名页（剔除名单外 2 人）
  **逐位一致**，甘新正 13.2 分钟第 1。
- 最终 admin 资产：index `6e88836a…` / js `676db62c…` / css `ca788ced…`。

## 任课老师 / 教学班维度（2026-12-24 上线）

背景：多班级期末考试共用一场比赛时，看板只能按整场名单看，且只有创建者/超管能打开。
现在支持按任课老师/班级查看，并让任课老师只读查看自己的班级。

- 班级归属（`contest/exam_classes.py`）：
  1. `Contest.teaching_classes` 非空 → 以显式绑定为准；
  2. 为空 → 自动推断：与学生名单 `exam_users` 有交集的教学班；
  3. 不属于任何关联班的学生标为「未分班」，仅创建者/超管可见。
- 权限（后端强制）：
  - 创建者/超管：`role=owner`，全部学生，可按 `class_id` / `teacher_id` 筛选（`class_id=unassigned` 查未分班），可管理（编辑/密码重置/导出）。
  - 关联班级任课老师：`role=teacher`，只读，仅本班学生；统计卡片、同 IP、异常、分页、xlsx 导出均按本班范围计算；
    其他班级学生、跨班同 IP、名单外提交都不下发；`can_manage=false`，前端隐藏编辑/密码面板/其他管理按钮。
  - 其他管理员：仍返回 `Contest does not exist`。
- 接口：`GET /api/admin/exam_dashboard?contest_id=&class_id=&teacher_id=&download=1`
  - 响应新增 `viewer`（role/can_manage/teacher_id）、`classes`（关联班级及名单人数）、`classes_bound`、`can_manage`、`unassigned_count`、`filters`；
  - rows 新增 `classes` / `class_names` / `teacher_names`；xlsx 主表新增「班级」「任课老师」列。
- 后台比赛列表：任课老师在 `/admin/contest` 可以看到自己教的班级的考试（`can_manage=false`），只保留考试看板入口；
  前端用「任课老师」标签标识，隐藏编辑/删除/下载等管理按钮。
- 测试：`contest/tests_exam_dashboard.py` 新增 `ExamDashboardClassScopeTest`（7 条）。
- 注意：超级管理员（如 hlzeng）按既有规则仍可看全部；c551 393 人正好按 6 个教学班分布（0 重叠）。
