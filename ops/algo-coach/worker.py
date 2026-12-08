#!/usr/bin/env python3
"""
Coach Worker — processes the review queue when the judge is idle.
Checks CPU load and judge queue depth before grabbing a task.
Generates a structured review report via Ollama + DeepSeek-R1.
"""

import json
import logging
import os
import random
import re
import subprocess
import sys
import time

import requests

sys.path.insert(0, "/opt/algo-coach")
from models import db_session, get_db

OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
MODEL = "qwen2.5-coder:7b"  # Code-specialized model for bug fixing (upgraded from 3B)
# ⚠️ 教练 API 现在只绑 docker0 网关（2026-10-01 收敛暴露面），
# 写 127.0.0.1 会连不上。本机访问 172.18.0.1 同样走本地、不出网。
COACH_API = "http://172.18.0.1:5000/coach"

# ── 云端后端（白天） ──────────────────────────────────────────────
# 2026-10-12：老师要求白天（低峰窗口之外）改调云端 API 出报告，夜间继续用本地 Ollama。
# 本地 Ollama 占 CPU（曾 340%），只能夜间跑；云端不占本机资源，白天可安全跑。
#
# ⚠️ 这里用 requests 原生 HTTP 而不是 anthropic SDK：本机只有 Python 3.6.9，
#    SDK 需要 >=3.8，装不上。（端点是 DeepSeek 的 Anthropic 兼容 API。）
CLOUD_ENABLED      = os.environ.get("COACH_CLOUD_ENABLED", "1") == "1"
CLOUD_URL          = os.environ.get("COACH_CLOUD_URL",
                                    "https://api.deepseek.com/anthropic/v1/messages")
# ⚠️ 必须用裸模型 id。环境里的 ANTHROPIC_MODEL=deepseek-flash[1m] 是 Claude Code 的别名，
#    直接当 model 传会 400。
CLOUD_MODEL        = os.environ.get("COACH_CLOUD_MODEL", "deepseek-flash")
CLOUD_TIMEOUT      = float(os.environ.get("COACH_CLOUD_TIMEOUT", "60"))
CLOUD_MAX_TOKENS   = int(os.environ.get("COACH_CLOUD_MAX_TOKENS", "1500"))
# 报告 v2：给模型看带行号的代码；上限 8000 字符（scanner 入库同步放宽）。
MAX_PROMPT_CODE_CHARS = 8000
CLOUD_MAX_RETRY    = int(os.environ.get("COACH_CLOUD_MAX_RETRIES", "2"))
CLOUD_DAY_CAP      = int(os.environ.get("COACH_CLOUD_MAX_CALLS_PER_DAY", "500"))
BACKEND_OVERRIDE   = os.environ.get("COACH_BACKEND", "auto")   # auto | cloud | ollama
DRY_RUN            = os.environ.get("COACH_DRY_RUN") == "1"
CLOUD_DISABLE_FLAG = "/opt/algo-coach/.no_cloud"     # touch 一下即热回退到本地，不用重启
CLOUD_KEY_FILE     = "/opt/algo-coach/.cloud_api_key"
BUDGET_FILE        = "/opt/algo-coach/.cloud_budget.json"
OLLAMA_TIMEOUT     = 600                             # 本地推理慢，保持原值

# ── 免费云端（AMD Radeon Cloud TokenFactory，优先）─────────────────
# 2026-11-18 老师要求：全部走免费 API，付费 DeepSeek 只做兜底，本地 Ollama 不再使用。
# 同一把 rc- key 可调 AMD 上的多个免费模型；DeepSeek-V4.1-Flash 常被挤满(429)，
# 自动切到 Gemma-4-31B-IT，两个都失败才落到付费 DeepSeek。
FREE_ENABLED       = os.environ.get("COACH_FREE_ENABLED", "1") == "1"
FREE_URL           = os.environ.get("COACH_FREE_URL",
                                    "https://developer.amd.com.cn/radeon/api/v1/messages")
# 2026-11-18 追加 Qwen3.8-27B / MiMo-V2.6-Flash（同一把 key、同一 base URL）。
# 顺序按「质量 → 速度」：DeepSeek 常满(94%)→ Qwen(实测 11s) → MiMo(实测 4.6s) → Gemma(负载高时 70s+)。
FREE_MODELS        = [m.strip() for m in os.environ.get(
                        "COACH_FREE_MODELS",
                        "DeepSeek-V4.1-Flash,Qwen3.8-27B,MiMo-V2.6-Flash,"
                        "Gemma-4-31B-IT").split(",") if m.strip()]
FREE_KEY_FILE      = "/opt/algo-coach/.free_api_key"
FREE_TIMEOUT       = float(os.environ.get("COACH_FREE_TIMEOUT", "90"))
FREE_MAX_RETRY     = int(os.environ.get("COACH_FREE_MAX_RETRIES", "3"))
FREE_DISABLE_FLAG  = "/opt/algo-coach/.no_free"      # touch 一下即热跳过免费，不用重启
ALL_CLOUD          = os.environ.get("COACH_ALL_CLOUD", "1") == "1"
OLLAMA_LAST_RESORT = os.environ.get("COACH_OLLAMA_LAST_RESORT", "0") == "1"

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s")
logger = logging.getLogger("worker")


# ── Judge Idle Detection ──────────────────────────────────────────

def judge_queue_depth() -> int:
    """Count pending submissions in judge queue."""
    try:
        r = subprocess.run(
            ["sudo", "docker", "exec", "judge-server", "bash", "-c",
             "ls /judge/queue/ 2>/dev/null | wc -l"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10
        )
        return int(r.stdout.strip() or 0)
    except Exception:
        return 999  # Assume busy if we can't check


def is_judge_idle() -> bool:
    """Judge is idle if queue is empty and CPU load is very low.
    Relax the CPU gate when COACH_RELAX_CPU is set (night, Ollama's own load
    would otherwise wedge us) or when running on the cloud backend — a cloud
    call costs the box no CPU at all.
    NOTE: the judge-queue-empty gate is kept in every mode — we must still not
    add Postgres/AC-check load while submissions are waiting."""
    try:
        load = os.getloadavg()[0]
    except Exception:
        return False

    queue = judge_queue_depth()
    relax_cpu = (os.environ.get("COACH_RELAX_CPU") == "1") or \
                (current_backend() == "cloud")

    if relax_cpu:
        # Only check judge queue, ignore CPU (Ollama / cloud contribute no local load)
        idle = queue == 0
        if not idle:
            logger.debug(f"Judge busy: queue={queue}")
        return idle

    # Day mode: judge queue must be empty AND CPU not too busy
    idle = queue == 0 and load < 2.0
    if not idle:
        logger.debug(f"Judge busy: queue={queue}, load={load:.1f}")
    return idle


# ── 低峰窗口 ──────────────────────────────────────────────────────
# 老师要求：算法教练只在低峰跑，绝不和 OJ 抢资源。
# 窗口按【北京时间】小时计，默认 00:00-08:00 —— 这是实测 OJ 流量最低的时段，
# 只占全天请求的 1.2~1.6%；而 16:00-21:00 的高峰占 11~20%。
# 这只在窗口内处理队列：即使被健康检查脚本拉起来，窗口外也只是空转。
COACH_WINDOW_START = int(os.environ.get("COACH_WINDOW_START", "0"))
COACH_WINDOW_END = int(os.environ.get("COACH_WINDOW_END", "8"))


def in_coach_window() -> bool:
    """当前是否在允许跑算法教练的低峰窗口内。支持跨零点（如 23-7）。"""
    hour = time.localtime().tm_hour
    if COACH_WINDOW_START < COACH_WINDOW_END:
        return COACH_WINDOW_START <= hour < COACH_WINDOW_END
    return hour >= COACH_WINDOW_START or hour < COACH_WINDOW_END


# ── 后端选择（云端 / 本地） ────────────────────────────────────────

# 非 None 表示云端已被判定不可用（鉴权/参数错误），本进程不再尝试。
# 只有重启 worker 才会清空 —— 避免拿错误的 key 一直打 API。
_cloud_fatal_error = None
# 免费端点按模型记录「永久不可用」（404 模型下线 / 400 参数错误等），
# 429/5xx/超时只是暂时，下一轮还会再试。
_free_dead_models = set()


class FatalCloudError(Exception):
    """鉴权/参数错误 —— 重试没有意义，直接停用云端。"""


def _read_key_file(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except (IOError, OSError):
        return None


def _cloud_key():
    """取云端 key：环境变量优先，其次读 root 600 的密钥文件。

    ⚠️ cron 里 `sudo nohup` 启动的进程是 env_reset 的，.bashrc 导出的
    ANTHROPIC_API_KEY 传不进来 —— 所以必须有文件兜底。"""
    k = os.environ.get("COACH_CLOUD_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")
    if k:
        return k.strip()
    return _read_key_file(CLOUD_KEY_FILE)


def _free_key():
    """免费 AMD 端点 key：环境变量优先，其次 /opt/algo-coach/.free_api_key。"""
    k = os.environ.get("COACH_FREE_API_KEY")
    if k:
        return k.strip()
    return _read_key_file(FREE_KEY_FILE)


def free_ok() -> bool:
    """免费端点现在还能不能用（未禁用 + 有 key + 还有未判死的模型）。"""
    if not FREE_ENABLED or os.path.exists(FREE_DISABLE_FLAG) or not _free_key():
        return False
    return any(m not in _free_dead_models for m in FREE_MODELS)


def current_backend() -> str:
    """唯一的后端判定点。

    2026-11-18 起默认 ALL_CLOUD：全天都走云端（免费 AMD 优先 → 付费 DeepSeek 兜底），
    不再按低峰窗口切本地 Ollama。只有 COACH_ALL_CLOUD=0 才恢复老的
    「窗口内 Ollama / 窗口外云端」逻辑；COACH_OLLAMA_LAST_RESORT=1 时云端全挂才回落本地。

    每轮循环都调用，所以 `touch /opt/algo-coach/.no_cloud|.no_free` 最多一轮就生效。"""
    if BACKEND_OVERRIDE in ("cloud", "ollama"):
        return BACKEND_OVERRIDE
    if ALL_CLOUD:
        if free_ok() or cloud_ok():
            return "cloud"
        return "ollama" if OLLAMA_LAST_RESORT else "cloud"
    if not CLOUD_ENABLED or os.path.exists(CLOUD_DISABLE_FLAG) or _cloud_fatal_error:
        return "ollama"
    return "ollama" if in_coach_window() else "cloud"


def _budget_read() -> dict:
    """当日云端用量计数（跨天自动归零）。"""
    today = time.strftime("%Y-%m-%d")
    try:
        with open(BUDGET_FILE) as f:
            d = json.load(f)
    except Exception:
        d = {}
    if d.get("date") != today:
        d = {"date": today, "calls": 0, "in_tok": 0, "out_tok": 0,
             "free_calls": 0, "free_in_tok": 0, "free_out_tok": 0,
             "free_by_model": {}}
    d.setdefault("free_calls", 0)
    d.setdefault("free_in_tok", 0)
    d.setdefault("free_out_tok", 0)
    d.setdefault("free_by_model", {})
    return d


def _budget_write(d: dict) -> None:
    try:
        tmp = BUDGET_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, BUDGET_FILE)
    except Exception as e:
        logger.warning(f"预算文件写入失败: {e}")


def _budget_add_attempt() -> None:
    d = _budget_read()
    d["calls"] = d.get("calls", 0) + 1
    _budget_write(d)


def _budget_add_tokens(usage: dict) -> None:
    d = _budget_read()
    d["in_tok"] = d.get("in_tok", 0) + int(usage.get("input_tokens") or 0)
    d["out_tok"] = d.get("out_tok", 0) + int(usage.get("output_tokens") or 0)
    _budget_write(d)


def _free_budget_add_attempt(model: str) -> None:
    d = _budget_read()
    d["free_calls"] = d.get("free_calls", 0) + 1
    by = d.setdefault("free_by_model", {})
    by[model] = by.get(model, 0) + 1
    _budget_write(d)


def _free_budget_add_tokens(usage: dict) -> None:
    d = _budget_read()
    d["free_in_tok"] = d.get("free_in_tok", 0) + int(usage.get("input_tokens") or 0)
    d["free_out_tok"] = d.get("free_out_tok", 0) + int(usage.get("output_tokens") or 0)
    _budget_write(d)


def _paid_ok() -> bool:
    """付费 DeepSeek 是否可用（未被判死 + 有 key + 没超当日预算）。"""
    if _cloud_fatal_error or not _cloud_key():
        return False
    return _budget_read().get("calls", 0) < CLOUD_DAY_CAP


def cloud_ok() -> bool:
    """任意云端后端（免费 AMD 或付费 DeepSeek）现在还能不能用。"""
    return free_ok() or _paid_ok()


def _cloud_fatal(reason) -> None:
    global _cloud_fatal_error
    _cloud_fatal_error = str(reason)
    logger.error("付费云端已停用（%s）—— 后续只走免费 AMD 端点" % (reason,))


def _free_fatal(model: str, reason) -> None:
    """某个免费模型永久不可用（404/400/401）—— 本进程不再尝试它。"""
    if model not in _free_dead_models:
        _free_dead_models.add(model)
        logger.error("免费模型 %s 已停用（%s）—— 换下一个免费模型" % (model, reason))


def cloud_fallback_ok() -> bool:
    """本地 Ollama 失败时能否回退云端。

    夜间窗口本来是为了「不占本机 CPU」才用 Ollama；云端不占 CPU，所以超时后
    回退云端不影响 OJ。尊重三个既有开关：云端总开关、`.no_cloud` 热开关、
    `COACH_BACKEND=ollama` 强制本地。"""
    return (CLOUD_ENABLED
            and BACKEND_OVERRIDE != "ollama"
            and not os.path.exists(CLOUD_DISABLE_FLAG)
            and cloud_ok())


def call_ollama(system: str, prompt: str) -> str:
    """本地 Ollama 推理（夜间）。原 generate_report 的请求部分，行为不变。"""
    payload = {
        "model": MODEL,
        "prompt": prompt,
        "system": system,
        "stream": False,
        "options": {
            "num_predict": 800,     # 报告 v2 有 6 个字段，500 容易被截断
            "num_ctx": 12288,       # 8000 字符带行号代码 + 题面，默认上下文会静默截断
            "temperature": 0.1,     # nearly deterministic for code
        }
    }
    r = requests.post(OLLAMA_URL, json=payload, timeout=OLLAMA_TIMEOUT)
    r.raise_for_status()
    return r.json().get("response", "")


def _post_messages(url: str, model: str, key: str, system: str, prompt: str,
                   max_retry: int, timeout: float, on_attempt=None,
                   on_tokens=None, label="cloud") -> str:
    """Anthropic /v1/messages 通用调用（免费 AMD 与付费 DeepSeek 共用）。

    ⚠️ deepseek 系模型会先返回 thinking 块再返回 text 块 ——
    必须只取 type=="text" 的块，否则拿到的是思考文本，LOC:/FIX:/WHY:/TAG: 一个都匹配不到。"""
    if not key:
        raise FatalCloudError("no api key configured for %s" % label)
    body = {
        "model": model,
        "max_tokens": CLOUD_MAX_TOKENS,   # Anthropic schema 必填
        "temperature": 0.1,
        "system": system,                 # 顶层字段，不是 message
        "messages": [{"role": "user", "content": prompt}],
        # 必须关掉思考：推理模型不关的话会先吐一大段 thinking 块，把 max_tokens 吃光。
        # 不支持的端点会忽略该字段（AMD 两个免费模型均已实测可接受）。
        "thinking": {"type": "disabled"},
    }
    headers = {
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }

    last = None
    for attempt in range(max_retry + 1):
        if not DRY_RUN and on_attempt:
            on_attempt()               # 每次尝试都计数（含重试/429）
        try:
            r = requests.post(url, json=body, headers=headers,
                              timeout=(10, timeout))
        except requests.RequestException as e:
            last = e
        else:
            if r.status_code in (401, 403):
                raise FatalCloudError("auth %s: %s" % (r.status_code, r.text[:200]))
            if r.status_code in (400, 404):
                raise FatalCloudError("http %s: %s" % (r.status_code, r.text[:200]))
            if r.status_code < 400:
                data = r.json()
                if not DRY_RUN and on_tokens:
                    on_tokens(data.get("usage") or {})
                if data.get("stop_reason") == "max_tokens":
                    logger.warning("%s 回复被 max_tokens=%d 截断" % (label, CLOUD_MAX_TOKENS))
                return "\n".join(
                    b.get("text", "") for b in (data.get("content") or [])
                    if b.get("type") == "text")
            if r.status_code != 429 and r.status_code < 500:
                raise FatalCloudError("http %s: %s" % (r.status_code, r.text[:200]))
            # 429（模型挤满）/ 5xx：可重试
            last = RuntimeError("http %s" % r.status_code)
            ra = r.headers.get("retry-after")
            if ra and ra.isdigit():
                time.sleep(min(float(ra), 30))
        time.sleep(min(2 ** attempt, 8) + random.random())
    raise last if last else RuntimeError("%s call failed" % label)


def _call_free_model(model: str, system: str, prompt: str) -> str:
    return _post_messages(
        FREE_URL, model, _free_key(), system, prompt,
        FREE_MAX_RETRY, FREE_TIMEOUT,
        on_attempt=lambda: _free_budget_add_attempt(model),
        on_tokens=_free_budget_add_tokens,
        label="free/" + model)


def _call_paid(system: str, prompt: str) -> str:
    return _post_messages(
        CLOUD_URL, CLOUD_MODEL, _cloud_key(), system, prompt,
        CLOUD_MAX_RETRY, CLOUD_TIMEOUT,
        on_attempt=_budget_add_attempt,
        on_tokens=_budget_add_tokens,
        label="paid/" + CLOUD_MODEL)


def call_cloud(system: str, prompt: str) -> str:
    """云端报告生成：免费 AMD 优先，付费 DeepSeek 兜底。

    免费侧依次试 FREE_MODELS（默认 DeepSeek-V4.1-Flash → Gemma-4-31B-IT）；
    被挤满(429)/超时只跳过本模型，鉴权/模型下线(400/404)则本进程拉黑该模型。
    两个免费模型都不行才落到付费 DeepSeek。"""
    errors = []
    if free_ok():
        for model in FREE_MODELS:
            if model in _free_dead_models:
                continue
            try:
                text = _call_free_model(model, system, prompt)
                if text and text.strip():
                    logger.info("报告生成走免费模型 %s" % model)
                    return text
                errors.append("%s: empty" % model)
                logger.warning("免费模型 %s 返回空文本，换下一个" % model)
            except FatalCloudError as e:
                errors.append("%s: %s" % (model, e))
                _free_fatal(model, e)
            except Exception as e:
                errors.append("%s: %s" % (model, e))
                logger.warning("免费模型 %s 失败: %s" % (model, e))
    if _paid_ok():
        logger.info("免费端点均不可用，回退付费 DeepSeek (%s)" % CLOUD_MODEL)
        return _call_paid(system, prompt)
    raise RuntimeError("no cloud provider available (%s)" % "; ".join(errors or ["free disabled, paid capped/dead"]))


# ── Review Generation ─────────────────────────────────────────────

# ── 报告 v2（2026-11-02）──────────────────────────────────────────
# 目标：每份报告都能直接告诉学生「第几行错、原句是什么、最小的改法、为什么、怎么自测」。
# 旧格式（BUG/ISSUE/FIX/WHY/TAG）仍由 parse_report 兼容，回滚时不会炸。
_CODE_RULES = """输入代码带行号（格式：  7| 代码）。行号只用于定位，输出里不要抄行号。
若代码中出现“省略第 X-Y 行”且 bug 在省略区，LOC 写“未定位（代码过长）”，不要猜。
只指出最关键的 1 个错误；能改一行就不要重写整份程序。BAD 只保留真正出错的行，FIX 尽量与 BAD 行数相同。"""

_REPORT_FORMAT = """只输出下面 6 个字段，顺序固定，全部用简体中文；不要 Markdown、不要代码围栏、不要 ---、不要 **：

LOC: 第 N 行：一句话说明这一行的问题（或 第 N-M 行）；如果整个思路都错，写“整体思路：一句话”
BAD: 学生原代码中出错的那 1-3 行，逐字抄写，不带行号；整体重写时写“（见下方完整代码）”
FIX: 只放可直接替换的代码，不能写“整体思路/需要重写”等解释；整体重写时给完整正确代码
WHY: 只写 1 句话（≤80 字）：这一行为什么错、会导致什么结果；不要提第二处问题，不要重复代码
TEST: 只给 1 个最小输入和期望输出，能暴露这个 bug；不要写括号补充或多个场景
TAG: 类别｜一句提醒（类别只能是：边界条件/逻辑错误/变量混淆/初始化/循环条件/算法选错/输出格式/数组越界；提醒≤40字，只提醒这一类错误，不解释本题）"""


def _system_prompt(intro):
    return intro.strip() + "\n\n" + _CODE_RULES + "\n\n" + _REPORT_FORMAT


SYSTEM_FIX = _system_prompt(
    "你是 XMUOJ 的算法教练。学生的代码输出错误答案（WA）。"
    "请像助教一样指出具体的错误位置，并给出最小修改。")

SYSTEM_PARTIAL = _system_prompt(
    "你是 XMUOJ 的算法教练。学生的代码只通过了部分测试点（部分正确）。"
    "请重点检查边界条件、特殊输入、极值和初始化，指出具体位置并给出最小修改。")

SYSTEM_RUNTIME_ERROR = _system_prompt(
    "你是 XMUOJ 的算法教练。学生的 Python 代码运行时报错（Runtime Error）。"
    "请写明异常类型（TypeError/ValueError/IndexError/KeyError/NameError/"
    "EOFError/ZeroDivisionError 等）和触发位置，并给出最小修改。")


def fetch_problem_context(submission_id: str) -> str:
    """取题面（描述 + 输入/输出说明 + 公开样例）喂给模型。

    原来 prompt 里**只有题目名字**，模型只能靠猜——实测两个模型都在讲"没处理负数输入"
    这类套话，而真 bug（比如钞票和硬币的浮点累积误差）根本推不出来。

    ⚠️ 只取**公开**信息：题面 + 样例。**故意不含隐藏测试用例**，
    否则报告一旦被 TA 通过发给学生，就等于泄露测试数据。
    """
    import json as _json
    sql = ("SELECT row_to_json(t) FROM ("
           " SELECT p.description, p.input_description, p.output_description, p.samples"
           " FROM submission s JOIN problem p ON p.id = s.problem_id"
           " WHERE s.id = %s LIMIT 1) t" % ("'" + submission_id.replace("'", "''") + "'"))
    try:
        r = subprocess.run(
            ["sudo", "docker", "exec", "oj-postgres", "psql", "-U", "onlinejudge",
             "-d", "onlinejudge", "-t", "-A", "-c", sql],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        raw = r.stdout.decode("utf-8", "replace").strip()
        if not raw:
            return ""
        row = _json.loads(raw)
    except Exception as e:
        logger.warning(f"取题面失败 {submission_id}: {e}")
        return ""

    def strip_html(s):
        s = re.sub(r"<br\s*/?>", "\n", s or "")
        s = re.sub(r"</(p|div|li|tr|h\d)>", "\n", s, flags=re.I)
        s = re.sub(r"<[^>]+>", "", s)
        s = s.replace("&nbsp;", " ").replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        return re.sub(r"\n{3,}", "\n\n", s).strip()

    parts = []
    d = strip_html(row.get("description"))
    if d: parts.append("题目描述：\n" + d[:800])
    i = strip_html(row.get("input_description"))
    if i: parts.append("输入格式：\n" + i[:400])
    o = strip_html(row.get("output_description"))
    if o: parts.append("输出格式：\n" + o[:400])
    samples = row.get("samples") or []
    if isinstance(samples, list) and samples:
        s0 = samples[0]
        if isinstance(s0, dict):
            parts.append("样例输入：\n%s\n样例输出：\n%s" %
                         (str(s0.get("input", ""))[:300], str(s0.get("output", ""))[:300]))
    return "\n\n".join(parts)


def number_code(code: str, max_chars: int = MAX_PROMPT_CODE_CHARS) -> str:
    """给代码加行号；超长时保留头尾，行号仍是学生文件里的真实行号。"""
    lines = (code or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines = [l if len(l) <= 400 else l[:397] + "…" for l in lines]
    cost = sum(len(l) + 6 for l in lines)
    if cost <= max_chars:
        return "\n".join("%4d| %s" % (i + 1, l) for i, l in enumerate(lines))

    head, used = [], 0
    for i, line in enumerate(lines):
        if used + len(line) + 6 > max_chars * 0.6:
            break
        head.append((i + 1, line))
        used += len(line) + 6
    tail, used_t = [], 0
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i]
        if used_t + len(line) + 6 > max_chars * 0.4:
            break
        tail.append((i + 1, line))
        used_t += len(line) + 6
    tail.reverse()

    if not head and not tail:
        return "（代码过长，无法展示）"
    head_txt = "\n".join("%4d| %s" % (n, l) for n, l in head)
    tail_txt = "\n".join("%4d| %s" % (n, l) for n, l in tail)
    if not head:
        return "……（前面省略）……\n" + tail_txt
    if not tail:
        return head_txt + "\n……（后续省略）……"
    gap_start = head[-1][0] + 1
    gap_end = tail[0][0] - 1
    if gap_start > gap_end:
        return head_txt + "\n" + tail_txt
    return (head_txt + "\n……（中间省略第 %d-%d 行）……\n" % (gap_start, gap_end)
            + tail_txt)


def generate_report(username: str, problem_id: str, problem_title: str,
                    code: str, fail_count: int, review_type: str = "wa",
                    submission_id: str = "") -> dict:
    """Generate a student-friendly bug-fix report (v2 contract)."""
    code = code or ""
    numbered = number_code(code, MAX_PROMPT_CODE_CHARS)
    line_count = len(code.replace("\r\n", "\n").split("\n"))

    # 题面上下文：没有它模型只能靠题目名字猜（见 fetch_problem_context 的说明）
    ctx = fetch_problem_context(submission_id) if submission_id else ""
    ctx_block = ("题目信息：\n" + ctx + "\n\n") if ctx else ""

    code_block = "代码（共 %d 行，行号仅供定位）：\n%s\n\n" % (line_count, numbered)
    if review_type == "runtime_error":
        prompt = (f"运行错误(Runtime Error) {fail_count}次。题目: {problem_title}。\n\n"
                  + ctx_block + code_block +
                  "请定位抛出异常的那一行（写明异常类型），给出最小修改。")
        system = SYSTEM_RUNTIME_ERROR
    elif review_type == "wa":
        prompt = (f"WA {fail_count}次。题目: {problem_title}。\n\n"
                  + ctx_block + code_block +
                  "请找出导致 WA 的具体错误位置，给出最小修改。")
        system = SYSTEM_FIX
    else:  # partial
        prompt = (f"部分正确 {fail_count}次。题目: {problem_title}。\n\n"
                  + ctx_block + code_block +
                  "请找出没处理好的边界条件或特殊情况，给出最小修改。")
        system = SYSTEM_PARTIAL

    backend = current_backend()
    start = time.time()

    def try_cloud(p):
        try:
            return call_cloud(system, p)
        except FatalCloudError as exc:
            _cloud_fatal(exc)
            return None
        except Exception as exc:
            logger.error(f"cloud 生成失败: {exc}")
            return None

    if backend == "cloud":
        raw = try_cloud(prompt)
        if raw is None:
            return None
    else:
        try:
            raw = call_ollama(system, prompt)
        except Exception as e:
            logger.error(f"ollama 后端失败: {e}")
            # 2026-11-02：云端不占本机 CPU，本地超时/宕机后回退一次。
            if not cloud_fallback_ok():
                return None
            logger.info("回退云端重试（本地 Ollama 失败，云端不占本机 CPU）")
            raw = try_cloud(prompt)
            if raw is None:
                return None
            backend = "cloud"

    out = parse_report(raw, time.time() - start)

    # 本地输出格式不合格 = 本地失败 → 回退云端（不然会写一份空报告）
    if not out.get("_valid") and backend == "ollama" and cloud_fallback_ok():
        logger.warning("本地输出字段不完整，回退云端重试")
        raw2 = try_cloud(prompt)
        if raw2:
            backend, raw = "cloud", raw2
            out = parse_report(raw, time.time() - start)

    # 云端仍不合格 → 一次格式修复调用（只要求按 6 字段重出）
    if not out.get("_valid") and backend == "cloud" and cloud_ok():
        logger.warning("报告字段不完整，发起一次格式修复调用")
        repair = ("你上一次的输出没有遵守格式。请只按下面 6 个字段重新输出，"
                  "不要解释、不要 Markdown：LOC/BAD/FIX/WHY/TEST/TAG。\n\n"
                  "上一次输出：\n" + raw)
        raw2 = try_cloud(repair)
        if raw2:
            out2 = parse_report(raw2, time.time() - start)
            if out2.get("_valid"):
                out, raw = out2, raw2

    # 整体重写场景：模型只写“需重写”而不给代码 → 再要一次完整代码
    if (out.get("_valid") and not _looks_like_code(out.get("fix"))
            and _is_full_rewrite(out.get("loc"), out.get("fix"))
            and backend == "cloud" and cloud_ok()):
        logger.warning("整体重写场景缺少完整代码，发起一次补代码调用")
        repair = ("你上一次输出的 FIX 不是代码（或只有解释）。请重新输出完整的 6 个字段；"
                  "FIX 必须是可直接运行的完整正确代码，不要写解释。\n\n上一次输出：\n" + raw)
        raw2 = try_cloud(repair)
        if raw2:
            out2 = parse_report(raw2, time.time() - start)
            if out2.get("_valid") and _looks_like_code(out2.get("fix")):
                out = out2

    if not out.get("_valid"):
        logger.error("报告解析后仍缺少 LOC/FIX 等必要字段，判定生成失败")
        return None

    out["_backend"] = backend
    logger.info(f"Report via {backend} in {out['_gen_time']:.0f}s "
                f"for {username}/{problem_id}")
    return out


# 字段别名：新契约是 LOC/BAD/FIX/WHY/TEST/TAG；同时兼容旧的 BUG/ISSUE 与中文标签。
_FIELD_ALIASES = [
    ("LOC", ("LOC", "BUG", "ISSUE", "错误位置", "位置")),
    ("BAD", ("BAD", "CODE", "原代码", "错误代码")),
    ("FIX", ("FIX", "修改", "修复")),
    ("WHY", ("WHY", "原因", "为什么")),
    ("TEST", ("TEST", "自测", "验证")),
    ("TAG", ("TAG", "类型", "标签")),
]
_ALIAS_TO_FIELD = {}
for _canon, _names in _FIELD_ALIASES:
    for _n in _names:
        _ALIAS_TO_FIELD[_n.lower()] = _canon
_MARKER_RE = re.compile(
    r"(?m)^[ \t]*(?:\*\*)?(%s)(?:\*\*)?[ \t]*[:：][ \t]*(?:\*\*)?" %
    "|".join(re.escape(n) for n in sorted(_ALIAS_TO_FIELD, key=len, reverse=True)),
    re.IGNORECASE)


def _extract_fields(text):
    """按行首标记切片；代码里的冒号不会干扰。"""
    matches = list(_MARKER_RE.finditer(text))
    out = {}
    for i, m in enumerate(matches):
        canon = _ALIAS_TO_FIELD.get(m.group(1).lower())
        if not canon:
            continue
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        val = text[m.end():end].strip()
        if canon not in out or not out[canon]:
            out[canon] = val
    return out


def _strip_linenos(text):
    """模型有时会抄回 "7| code"；只有多数行都像行号时才剥，避免误伤 C++。"""
    lines = [l for l in text.split("\n") if l.strip()]
    if not lines:
        return text
    numbered = sum(1 for l in lines
                   if re.match(r"^\s*\d{1,6}\s*[|｜]\s?", l))
    if numbered and numbered >= 0.6 * len(lines):
        return "\n".join(re.sub(r"^\s*\d{1,6}\s*[|｜]\s?", "", l)
                         for l in text.split("\n"))
    return text


def _clean_field(text, is_code=False):
    """去掉围栏/语言标签/加粗；代码字段再剥掉模型抄回的行号。"""
    text = text or ""
    text = re.sub(r"(?m)^[ \t]*```[a-zA-Z0-9_+.-]*[ \t]*$", "", text)
    text = text.replace("```", "")
    text = text.strip()
    text = re.sub(r"(?i)^(python3?|py|cpp|c\+\+|java|c|javascript)\s*\n",
                  "", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    if is_code:
        text = _strip_linenos(text)
    return text.strip()


def _one_line(text):
    return re.sub(r"\s+", " ", (text or "").strip())


def _clip(text, limit):
    """按行边界截断，避免把代码/句子从中间切断。"""
    text = text or ""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    nl = cut.rfind("\n")
    if nl > limit * 0.6:
        cut = cut[:nl]
    return cut.rstrip() + "…"


def parse_report(raw: str, elapsed: float) -> dict:
    """解析报告 v2；兼容旧的 BUG/ISSUE/FIX/WHY/TAG 格式。"""
    cleaned = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.DOTALL).strip()
    f = _extract_fields(cleaned)
    rep = {
        "loc": _one_line(_clean_field(f.get("LOC", "")))[:400],
        "bad": _clip(_clean_field(f.get("BAD", ""), True), 1500),
        "fix": _clip(_clean_field(f.get("FIX", ""), True), 5000),
        "why": _clip(_clean_field(f.get("WHY", "")), 800),
        "test": _clip(_clean_field(f.get("TEST", "")), 800),
        "tag": _one_line(_clean_field(f.get("TAG", "")))[:200],
        "raw_report": cleaned,
        "_gen_time": elapsed,
    }
    # FIX 是必须的；LOC/WHY 至少有一个，否则视为模型没按格式输出。
    rep["_valid"] = bool(rep["fix"]) and bool(rep["loc"] or rep["why"])
    return rep


def _extract_line_no(loc):
    m = re.search(r"第\s*(\d+)(?:\s*[-–—~至]\s*(\d+))?\s*行", loc or "")
    if not m:
        return None, None
    return int(m.group(1)), int(m.group(2) or m.group(1))


def _excerpt(code, start=None, end=None, pad=3, max_lines=8):
    """模型没给 BAD 时，从原代码抽该行 ±3 行。"""
    lines = (code or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not lines or not start:
        return ""
    s = max(1, start - pad)
    e = min(len(lines), (end or start) + pad)
    if e - s + 1 > max_lines:
        e = s + max_lines - 1
    return "\n".join("%4d| %s" % (i, lines[i - 1]) for i in range(s, e + 1))


def _indent_code(text, n=3):
    return "\n".join((" " * n + l) if l.strip() else "" for l in text.split("\n"))


def _numbered_code(text, start):
    return "\n".join("%4d| %s" % (start + i, l)
                     for i, l in enumerate(text.split("\n")))


def _is_full_rewrite(loc, fix):
    loc = loc or ""
    fix = fix or ""
    return (loc.startswith("整体思路") or loc.startswith("整体重写")
            or fix.startswith("整体思路") or fix.startswith("整体重写")
            or fix.startswith("需要重写") or fix.startswith("需重写"))


def _looks_like_code(text):
    """粗略判断模型给的是代码还是解释（用于选择“最小修改/修改思路”标题）。"""
    lines = [l for l in (text or "").split("\n") if l.strip()]
    if not lines:
        return False
    hits = 0
    for l in lines:
        if l[:1] in (" ", "\t") or re.search(
                r"[=:;(){}\[\]]|\b(if|else|for|while|def|return|print|input|import)\b", l):
            hits += 1
    return hits >= max(1, len(lines) * 0.6)


def render_report(rep, code):
    """把解析结果渲染成现有三个字段（纯文本、pre-wrap 友好）。

    code_analysis = 定位 + 原代码摘录 + 最小修改
    hints         = 为什么 + 自测
    common_pitfall= 类别｜提醒
    """
    loc = (rep.get("loc") or "").strip()
    bad = (rep.get("bad") or "").strip()
    fix = (rep.get("fix") or "").strip()
    why = (rep.get("why") or "").strip()
    test = (rep.get("test") or "").strip()
    tag = (rep.get("tag") or "").strip()
    start, end = _extract_line_no(loc)
    fix_is_code = _looks_like_code(fix)
    full_rewrite = _is_full_rewrite(loc, fix)

    # 模型没给原代码时，用真实代码补一段（这正是“标注不清晰”的解法）
    if not bad and start:
        bad = _excerpt(code, start, end)
    if bad.startswith("（见下方") or bad.startswith("(见下方"):
        bad = ""

    fix_lines = [l for l in fix.split("\n") if l.strip()]
    bad_lines = [l for l in bad.split("\n") if l.strip()]
    # 修补后模型可能给了整份程序，但 LOC 仍写“第 1 行”：按篇幅判断，别叫“最小修改”
    rewrite_code = (full_rewrite or
                    (len(fix_lines) >= 6 and
                     len(fix_lines) > max(1, len(bad_lines)) * 3))

    parts = []
    if full_rewrite:
        parts.append("📍 修改思路\n" + (loc or "整体重写"))
    else:
        parts.append("📍 错误位置\n" + (loc or "未定位到具体行"))
    if bad:
        parts.append("❌ 原代码\n" +
                     (_numbered_code(bad, start) if start else _indent_code(bad)))
    if fix:
        if rewrite_code:
            header = "✅ 正确代码" if fix_is_code else "✅ 修改思路"
        else:
            header = "✅ 最小修改"
        body = _indent_code(fix) if fix_is_code else fix
        parts.append(header + "\n" + body)
    code_analysis = "\n\n".join(parts)

    hint_parts = []
    if why:
        hint_parts.append("🧠 为什么\n" + why)
    if test:
        hint_parts.append("🧪 自测\n" + test)
    hints = "\n\n".join(hint_parts)
    return code_analysis, hints, tag


def _one_sentence(text, limit=160):
    t = _one_line(text)
    if not t:
        return ""
    m = re.search(r"[。！？!?]", t)
    if m and m.end() >= 4:
        t = t[:m.end()]
    if len(t) > limit:
        cut = t[:limit]
        pos = max(cut.rfind("，"), cut.rfind("、"), cut.rfind(" "))
        if pos > limit * 0.5:
            cut = cut[:pos]
        t = cut.rstrip("，、 ") + "…"
    return t


def build_notification_text(rep):
    """通知只放定位 + 原因 + 标签；完整报告在提交页，避免从代码中间截断。"""
    lines = []
    loc = _one_sentence(rep.get("loc"), 80)
    why = _one_sentence(rep.get("why"), 160)
    tag = _one_sentence(rep.get("tag"), 100)
    if loc:
        lines.append("📍 " + loc)
    if why:
        lines.append("🧠 " + why)
    if tag:
        lines.append("🏷 " + tag)
    body = "\n".join(lines) or "教练已生成代码分析"
    if len(body) > 430:
        body = body[:430].rstrip() + "…"
    return body + "\n\n完整分析与修改建议见提交详情页。"


# ── Notification Push ──────────────────────────────────────────────

def push_notification(username: str, problem_id: str, problem_title: str,
                      submission_id: str, content: str) -> bool:
    """
    Push a coach report notification to the student via Django.
    Idempotent: skips if a notification for (username, problem_id) already exists.
    Passes data via stdin as JSON to avoid escaping headaches.
    Returns True if a new notification was created.
    """
    content = (content or "").strip() or "(无内容)"

    payload = json.dumps({
        "username": username,
        "problem_id": problem_id,
        "problem_title": problem_title,
        "submission_id": submission_id,
        "content": content,
    }, ensure_ascii=False)

    # Script inside Docker reads JSON from stdin, creates notification with dedup
    script = r"""
import os, sys, json
sys.path.insert(0, '/app')
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'oj.settings')
import django; django.setup()
from account.models import User
from notification.models import Notification

data = json.loads(sys.stdin.read())
username = data['username']
problem_id = data['problem_id']
problem_title = data['problem_title']
content = data['content']
submission_id = data['submission_id']

try:
    student = User.objects.get(username=username)
except User.DoesNotExist:
    print('SKIP: no_user')
    sys.exit(0)

title = f'[算法教练] {problem_id} {problem_title}'

if Notification.objects.filter(recipient=student, title=title).exists():
    print('SKIP: dup')
    sys.exit(0)

try:
    sender = User.objects.get(username='andy')
except User.DoesNotExist:
    sender = User.objects.filter(is_super_admin=True).first()

Notification.objects.create(
    sender=sender,
    recipient=student,
    title=title,
    content=content,
    link=f'/status/{submission_id}',
    is_read=False,
    is_deleted=False,
)
print('OK')
"""

    try:
        r = subprocess.run(
            ["sudo", "docker", "exec", "-i", "oj-backend", "python3", "-c", script],
            input=payload.encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
        )
        output = r.stdout.decode().strip()
        if "OK" in output:
            logger.info(f"  🔔 Notification pushed to {username}/{problem_id}")
            return True
        elif "dup" in output:
            logger.info(f"  ⏭ Notification skipped (dup) for {username}/{problem_id}")
            return False
        elif "no_user" in output:
            logger.warning(f"  ⚠ User {username} not found, skipped notification")
            return False
        else:
            logger.warning(f"  ⚠ Notification push unexpected output: {output[:200]}")
            if r.stderr:
                logger.warning(f"  stderr: {r.stderr.decode()[:200]}")
            return False
    except Exception as e:
        logger.error(f"  ✗ Notification push failed: {e}")
        return False


# ── Main Loop ─────────────────────────────────────────────────────

def drop_already_ac(batch: int = 300) -> int:
    """批量清掉「学生已经 AC 了」的队列项，返回清掉的条数。

    ⚠️ 原来是每处理一条就 shell 出去问一次 Postgres。实测约 **9 条 already-AC
    才出 1 份报告** —— 等于每出一份报告要打 9 次数据库。白天正是 OJ 高峰，
    这么打正是当初设低峰窗口要避免的事。改成一次查询 + 一条 DELETE。"""
    with db_session() as db:
        rows = db.execute(
            "SELECT id, username, problem_id FROM review_queue "
            "ORDER BY priority DESC, queued_at LIMIT ?", (batch,)).fetchall()
    if not rows:
        return 0

    def esc(s):
        return "'" + str(s).replace("'", "''") + "'"

    values = ",".join("(%s,%s)" % (esc(r["username"]), esc(r["problem_id"]))
                      for r in rows)
    sql = ("SELECT v.u || '|' || v.p FROM (VALUES %s) AS v(u,p) "
           "WHERE EXISTS (SELECT 1 FROM submission s "
           "JOIN problem pr ON s.problem_id = pr.id "
           "WHERE s.username = v.u AND pr._id = v.p AND s.result = 0)" % values)
    try:
        r = subprocess.run(
            ["sudo", "docker", "exec", "oj-postgres", "psql", "-U", "onlinejudge",
             "-d", "onlinejudge", "-t", "-A", "-c", sql],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        done = set(x for x in r.stdout.decode("utf-8", "replace").split() if x)
    except Exception as e:
        logger.warning(f"批量 AC 预筛失败（跳过，不影响主流程）: {e}")
        return 0

    ids = [r["id"] for r in rows
           if ("%s|%s" % (r["username"], r["problem_id"])) in done]
    if ids:
        with db_session() as db:
            db.execute("DELETE FROM review_queue WHERE id IN (%s)"
                       % ",".join("?" * len(ids)), ids)
            db.commit()
        logger.info("AC 预筛：一次清掉 %d 条（学生已 AC，无需报告）" % len(ids))
    return len(ids)


def has_done_report(db, username: str, problem_id: str) -> bool:
    """这个 (学生, 题目) 是不是已经有一份生成好的报告了。

    省钱用：push_notification 是按 (学生, 题目) 去重的，所以完全可能出现
    「花钱调了模型 → 通知被静默跳过」。调模型之前先查一次。"""
    return db.execute(
        "SELECT 1 FROM review_reports WHERE username=? AND problem_id=? "
        "AND status='done' LIMIT 1", (username, problem_id)).fetchone() is not None


def process_one() -> bool:
    """Process one item from the queue. Returns True if work was done."""
    with db_session() as db:
        # Clean stale locks (>120s) from crashed workers
        db.execute(
            "UPDATE review_queue SET locked_by=NULL, locked_at=NULL "
            "WHERE locked_by IS NOT NULL AND locked_at < ?",
            (time.time() - 120,)
        )

        # Claim next task
        task = db.execute(
            """SELECT id, username, problem_id, problem_title,
                      submission_id, wa_count, code_snippet, review_type
               FROM review_queue
               WHERE locked_by IS NULL
               ORDER BY priority DESC, queued_at
               LIMIT 1"""
        ).fetchone()

        if not task:
            logger.debug("Queue empty")
            return False

        task = dict(task)
        worker_id = f"worker-{os.getpid()}"

        # Lock it
        db.execute(
            "UPDATE review_queue SET locked_by = ?, locked_at = ? WHERE id = ?",
            (worker_id, time.time(), task["id"])
        )
        db.commit()

    # Check if student has already AC'd this problem since queuing
    # If yes, skip Ollama — no report needed
    try:
        result = subprocess.run(
            ["sudo", "docker", "exec", "oj-postgres", "psql", "-U", "onlinejudge",
             "-d", "onlinejudge", "-t", "-A", "-c",
             f"SELECT COUNT(*) FROM submission s JOIN problem p ON s.problem_id=p.id "
             f"WHERE s.username='{task['username']}' AND p._id='{task['problem_id']}' "
             f"AND s.result=0 LIMIT 1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10
        )
        if result.returncode == 0 and result.stdout.strip() == b'1':
            logger.info(f"Skipping {task['username']}/{task['problem_id']} — already AC")
            with db_session() as db:
                db.execute("DELETE FROM review_queue WHERE id = ?", (task["id"],))
                db.commit()
            return True  # did work (cleaned up)
    except Exception as e:
        logger.warning(f"AC check failed for {task['username']}/{task['problem_id']}: {e}")
        # Continue anyway — don't block queue if DB check fails

    # 已经有报告了就别再花一次模型调用（通知那边是按 (学生,题目) 去重的）
    with db_session() as db:
        if has_done_report(db, task["username"], task["problem_id"]):
            logger.info(f"Skipping {task['username']}/{task['problem_id']} — 已有报告")
            db.execute("DELETE FROM review_queue WHERE id = ?", (task["id"],))
            db.commit()
            return True

    # Generate report (outside transaction, can take minutes)
    review_type = task.get("review_type") or "wa"
    logger.info(f"Processing {task['username']}/{task['problem_id']} ({task['wa_count']} WA, type={review_type})...")
    report = generate_report(
        task["username"], task["problem_id"], task["problem_title"],
        task["code_snippet"], task["wa_count"], review_type,
        task.get("submission_id") or ""
    )

    with db_session() as db:
        now = time.time()
        if report:
            # 报告 v2：渲染成「定位 → 原代码 → 最小修改 / 为什么 → 自测 / 类别」
            code_analysis, hints, common_pitfall = render_report(
                report, task.get("code_snippet") or "")
            gen_time = report.get("_gen_time", 0)
            created = now - gen_time  # when the request was queued (approx)
            db.execute(
                """INSERT INTO review_reports
                   (username, problem_id, problem_title, submission_id, review_type,
                    status, code_analysis, hints, common_pitfall, created_at, processed_at)
                   VALUES (?, ?, ?, ?, ?, 'done', ?, ?, ?, ?, ?)""",
                (task["username"], task["problem_id"], task["problem_title"],
                 task["submission_id"], task.get("review_type", "wa"),
                 code_analysis, hints, common_pitfall, created, now)
            )
            logger.info(f"✓ Report saved for {task['username']}/{task['problem_id']}")
            # Immediately push notification to student (idempotent — skips if already sent)
            push_notification(
                task["username"], task["problem_id"], task["problem_title"],
                task["submission_id"], build_notification_text(report),
            )
        else:
            db.execute(
                """INSERT INTO review_reports
                   (username, problem_id, problem_title, submission_id,
                    status, code_analysis, created_at, processed_at)
                   VALUES (?, ?, ?, ?, 'failed', ?, ?, ?)""",
                (task["username"], task["problem_id"], task["problem_title"],
                 task["submission_id"],
                 "AI generation failed, will retry later",
                 time.time(), time.time())
            )

        # Remove from queue
        db.execute("DELETE FROM review_queue WHERE id = ?", (task["id"],))

    # 原来是恒 True —— 生成失败时 main() 会按"干过活"10 秒一轮，key 坏了就是死循环打 API。
    return bool(report)


def run_dry_run(submission_id=None) -> int:
    """只读自检：挑一条队列任务跑一次生成并打印结果。

    刻意**不** INSERT/DELETE、**不** push_notification、**不**写预算文件。"""
    with db_session() as db:
        cols = ("SELECT username, problem_id, problem_title, submission_id, "
                "wa_count, code_snippet, review_type FROM review_queue ")
        if submission_id:
            row = db.execute(cols + "WHERE submission_id = ? LIMIT 1",
                             (submission_id,)).fetchone()
        else:
            row = db.execute(cols + "ORDER BY priority DESC, queued_at LIMIT 1").fetchone()
    if not row:
        print("queue empty（队列里没有可自检的任务）")
        return 1
    row = dict(row)
    print("=== dry-run: %s/%s (%s WA, type=%s), backend=%s ===" % (
        row["username"], row["problem_id"], row["wa_count"],
        row.get("review_type") or "wa", current_backend()))
    rep = generate_report(
        row["username"], row["problem_id"], row["problem_title"],
        row["code_snippet"], row["wa_count"],
        row.get("review_type") or "wa", row.get("submission_id") or "")
    if rep is None:
        print("!! 生成失败（返回 None）")
        return 2
    printable = {k: v for k, v in rep.items() if k != "raw_report"}
    print(json.dumps(printable, ensure_ascii=False, indent=2))
    code_analysis, hints, pitfall = render_report(rep, row["code_snippet"])
    print("\n=== 学生可见预览 ===")
    print(code_analysis)
    print()
    print(hints)
    print()
    print(pitfall)
    print("\n=== 通知摘要 ===")
    print(build_notification_text(rep))
    ok = bool(rep.get("_valid"))
    print("\n[自检] backend=%s valid=%s loc=%r fix=%s" % (
        rep.get("_backend"), ok, (rep.get("loc") or "")[:60],
        bool(rep.get("fix"))))
    return 0 if ok else 3


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--child", action="store_true",
                        help="Running as child of parallel launcher")
    parser.add_argument("--dry-run", action="store_true",
                        help="只读自检一次生成，不写库/不发通知/不记预算")
    parser.add_argument("--submission-id", default=None,
                        help="配合 --dry-run：指定队列里某条任务的 submission_id")
    args = parser.parse_args()

    if args.dry_run:
        sys.exit(run_dry_run(args.submission_id))

    worker_id = os.environ.get("COACH_WORKER_ID", os.environ.get("WORKER_ID", "?"))
    relax = os.environ.get("COACH_RELAX_CPU") == "1"

    logger.info("%s worker-%s starting (backend=%s, relax_cpu=%s)..." % (
        "Child" if args.child else "Solo", worker_id, current_backend(), relax))

    paused = False
    while True:
        backend = current_backend()

        # 回退路径：云端没开（或被打死）且在窗口外 → 保持老行为，什么都不做。
        # 这里 sleep 而不是退出，因为 launcher 每 5 秒就会把退出的子进程重新拉起。
        if backend == "ollama" and not in_coach_window():
            if not paused:
                logger.info(
                    "云端未启用，低峰窗口外暂停（北京时间 %d:00，窗口 %d:00-%d:00）" % (
                        time.localtime().tm_hour, COACH_WINDOW_START, COACH_WINDOW_END))
                paused = True
            time.sleep(120)
            continue

        # 云端预算/鉴权不可用 → 停下，把任务留给夜间本地 Ollama
        if backend == "cloud" and not cloud_ok():
            if not paused:
                b = _budget_read()
                logger.info("云端不可用（%s，今日 %s/%s 次），任务留给夜间本地处理" % (
                    _cloud_fatal_error or "预算用尽", b.get("calls"), CLOUD_DAY_CAP))
                paused = True
            time.sleep(300)
            continue

        if paused:
            logger.info(f"恢复处理队列（backend={backend}）")
            paused = False

        # 先批量清掉「学生已经 AC 了」的项：一次查询换掉原来每条一次的 psql
        if drop_already_ac():
            continue

        if is_judge_idle():
            worked = process_one()
            # 干过活就短歇让 CPU 喘口气；队列空就长睡
            time.sleep(10 if worked else 60)
        else:
            # Judge busy, check again soon
            time.sleep(30)


if __name__ == "__main__":
    main()
