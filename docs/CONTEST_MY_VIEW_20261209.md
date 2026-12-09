# /contest「我的实验」默认视图（2026-12-09）

> 老师反馈：`/contest` 信息太多，老师/学生进来都要找与自己有关的实验。
> 目标：默认隐藏无关实验，保留「全部实验」入口。

## 1. 问题根因

- `ContestListAPI` 只按 `visible=True` 过滤，没有「这场实验面向谁」的概念。
- `UserProfile` 没有可靠的班级/老师字段：`major` 5936 条为空，`school` 混着学院、年级、
  班级甚至性别（`男` 380 条），不能用来判断任课关系。
- 现有「任课老师」下拉只是手动筛选，不是默认视图。

## 2. 快速版（2026-12-09 已上线）

不改数据库，只改前端默认视图：

- **老师/管理员**进入实验页且 URL 没有显式筛选时，默认 `owner=自己`，
  筛选栏出现「全部实验」按钮（写 `?all=1`，刷新/返回不会被默认值抢回）。
- **学生**从「任课老师」下拉选一次后，选择写进 `localStorage['xmuoj_my_teacher']`；
  下次进入实验页自动 `owner=该老师`。首次没有记录时显示引导条，列表仍是全部。
- 显式 `?owner=`、`?all=1`、`?keyword=` 优先，不叠加默认值 —— 老链接
  `/contest?keyword=曾鸣` 行为不变。
- 题库页（`/question-bank`）不参与任何默认筛选。
- 老师/管理员的选择**不写入** localStorage，避免「临时看别的老师」变成永久默认。

改动文件：

- `OnlineJudgeFE/src/pages/oj/views/contest/ContestList.vue`
  （`query.all`、`myDefaultOwner`、`isTeacherAccount`、`onShowMine/All`、
  `onTeacherChange` 记录学生选择、提示条、老师切换按钮）
- `OnlineJudgeFE/build/render-check.js` 新增 `checkMyContestDefault`（19/19）。

限制：学生选择是本机的、非权威；老师维护名单前只能用这个过渡方案。

## 3. 完整版：教学班（2026-12-09 晚已实施）

### 3.1 数据模型

```python
class TeachingClass(models.Model):
    name = models.TextField()                 # 例：2025级 Python 公共课
    teacher = models.ForeignKey(User, related_name="teaching_classes")
    term = models.TextField(null=True, blank=True)   # 例：2025-2026-1
    is_active = models.BooleanField(default=True)
    students = models.ManyToManyField(User, related_name="joined_teaching_classes", blank=True)
    create_time = models.DateTimeField(auto_now_add=True)

class Contest(models.Model):
    teaching_classes = models.ManyToManyField(TeachingClass, blank=True, related_name="contests")
```

- 学生可属于多个教学班（大一到大四、不同课程）。
- 助教代建的实验可以挂到教授的 `TeachingClass` 下。
- 迁移 **contest.0019**（已应用）。

### 3.2 后端 API

- `GET /api/contests?my=1`（仅实验分类生效）：
  - 老师/管理员：`created_by=request.user`；
  - 学生：`teaching_classes__students=request.user`（`.distinct()`）；
  - 未登录：忽略 `my=1`，行为不变。
- 新增 `GET /api/contest_my_info`：返回 `{has_class, classes:[{name, teacher_name}], teachers:[...]}`，
  供前端决定「默认只看我的」还是「回退全部 + 提示」。
- 老师后台：
  - `GET/POST/PUT/DELETE /api/admin/teaching_classes`（仅本人/超管）；
  - 学生名单替换接口复用考试名单的学号校验与搜索添加/Excel 粘贴导入。
- 实验创建/复制页增加「发给哪些教学班」多选（可空）。
- 旧数据：脚本按 `created_by` 把存量实验归入老师的默认教学班（term 取 start_time 所在学期）。

### 3.3 前端

- `/contest`：学生的默认 `my=1`（有教学班时）；没有教学班回退全部 + 现有引导条。
- 老师：保留当前「我的实验」默认 + 「全部实验」开关。
- 实验页显示当前班级/老师（如「2025级 Python 公共课 · 曹冬林」）。
- 后台新增「我的教学班」页面（班级增删、学生名单导入、关联实验批量勾选）。
- 题库页不变。

### 3.4 回退与风险

- 学生没有任何教学班时**显示全部**，绝不空列表；`?all=1` 始终可用。
- 未关联教学班的实验只在「全部」出现。
- `my=1` 是**视图筛选**，不改变 `visible` 的公开语义；不是权限隔离。
- 名单导入错误/过期：老师在后台可见「班级人数/最近导入时间」，可随时替换。

### 3.5 验收

- 单测：老师只看自己、学生只看本班、多班学生并集、无班级回退、未登录不变、`?owner` 优先。
- render-check：老师的「全部实验」、学生默认 `my=1`、无班级提示。
- staging（7777）给老师验收后再上生产。

## 4. 完整版实施记录（2026-12-09 晚）

### 4.1 已导入教学班（10 个，来自 `exam_rosters_2026python/`）

|老师|班级|人数|关联比赛（非题库）|
|---|---|---|---|
|李胜睿 andy|Python班（2026 级）|59|71|
|李胜睿 andy|公共课03班（2025 级）|77|14|
|李胜睿 andy|公共课12班（2025 级）|76|14|
|陈胤燃 HRChen|Python班|80|16|
|曾华琳 hlzeng|Python班|60|10|
|曾华琳 hlzeng|C程序设计班|111|0（暂无 C 实验）|
|王鸿吉 HJWang|Python班|54|13|
|曹冬林 DongLin|Python班|60|13|
|曾鸣 ZengMing|04班|80|13|
|宋庆禹 QYSong|Python班（推导，待核对）|66|10|

- 名单全部校验通过：**723 人次**、0 缺失学号、0 姓名不一致、跨班重复 0。
- 2026 级 7 个 Python/04 班并集 = **459 人**（458 名 2026 级 + 曾华琳班 1 名 2025 级学生），全覆盖。
- 导入脚本 `/home/ubuntu/teaching_classes_20261209/import_rosters.py`（幂等；`--apply` 写库），
  回滚数据 `rollback.json`。
- 多班老师匹配规则（按标题）：含「公共课」→ 公共课班；含 C程序/C语言 → C 班；
  含 Python → Python 班；都没提（如「期末机考模拟1」）→ 默认 Python 班。
  ⇒ 李胜睿：公共课 14 场只给 03/12 班，Python/专业课/OOP/模拟考 71 场给 Python 班。

### 4.2 代码

- `contest/models.py`：`TeachingClass`（name/teacher/term/students M2M）+
  `Contest.teaching_classes` M2M；迁移 **contest.0019**（已应用）。
- `ContestListAPI` 新增 `my=1`：
  - 老师：`created_by=me` 或 `teaching_classes__teacher=me`；
  - 学生：`teaching_classes__students=me` 或
    `teaching_classes__isnull=True AND created_by__teaching_classes__students=me`（按老师兜底）；
  - 题库分类忽略 `my`；匿名忽略 `my`。
- 新增 `GET /api/contest_my_info`：返回当前学生的教学班（名称/学期/老师）。
- 前端：学生有教学班 → 默认 `my=1`，显示「已关联班级：Python班（李胜睿）」并可切「全部实验」；
  没有教学班 → 回退到本机记住的老师 / 全部并提示。老师默认仍为 `owner=自己`。
- 测试：`contest.tests_teaching_class` 8 条 + 考试看板 12 条 = **20/20**；
  render-check **19/19**（「我的实验」用例覆盖 my=1、班级名、切换、无班回退）。

### 4.3 待办

- 宋庆禹 66 人为推导名单，等正式名单核对后替换。
- 教学班管理 UI（老师后台增删/导入/关联实验）暂未做；目前用脚本。新实验未指定教学班时，
  学生端会按创建者老师兜底。
- 实测：公共课学生只看到 `公共课实验五-字符串操作-习题`（408）；
  李胜睿 Python 班学生看到 6 场（420/421/500/501/502/528）；李胜睿本人看全部 7 场。

### 4.4 修复：登录资料异步导致的「仍看到全部」（2026-12-09 深夜）

- 现象：老师（超管）直开/刷新 `/contest` 仍看到全部。**与超管身份无关**。
- 根因：`store.profile` 由 NavBar 在 mounted 里异步拉取；ContestList 往往先挂载，
  此刻 `isAuthenticated=false` ⇒ 默认筛选被跳过、按「全部」取了一次数；资料到货后没有重新取数。
  nginx 日志可见该浏览器只请求了 `category=experiment`（无 owner/my），而学生端正常出现
  `contest_my_info` + `my=1`。
- 修复：`profileApplied` + `watch(user)` —— 资料到货且用户尚未手动筛选时，
  重置教学班缓存、重新 `init()`；已手动选老师/「全部」/搜索时不覆盖。
- 验证：lint / render-check 19/19；部署后刷新即可。
