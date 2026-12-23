"""每分钟执行：到点重置考试密码、考试窗口关闭后自动还原。

    python3 manage.py exam_password_tick [--verbose]

幂等，可重复执行；无动作时静默（cron 日志不会每分钟刷屏）。
"""

from django.core.management.base import BaseCommand
from django.utils.timezone import now

from contest.exam_password import tick


class Command(BaseCommand):
    help = "到点重置考试密码 / 考试结束后还原（幂等，每分钟 cron 调用）。"

    def add_arguments(self, parser):
        parser.add_argument("--verbose", action="store_true",
                            help="即使没有动作也输出一行")

    def handle(self, *args, **options):
        actions = tick()
        if actions:
            self.stdout.write("[%s] %s" % (now().isoformat(), actions))
        elif options.get("verbose"):
            self.stdout.write("[%s] no action" % now().isoformat())
