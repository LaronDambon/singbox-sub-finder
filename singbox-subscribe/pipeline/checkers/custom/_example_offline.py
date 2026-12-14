"""Скопируйте в user/checkers/local_label.py и добавьте local_label к включённым чекерам."""

from pipeline.checkers import Checker, CheckContext, CheckOutcome, CheckResult


class LocalLabel(Checker):
    name = "local_label"
    description = "Добавляет тег has-label для строк с непустым фрагментом после #"

    async def check(self, ctx: CheckContext) -> CheckResult:
        outcomes = {
            line: CheckOutcome(extra_tags="has-label")
            for line in ctx.lines if line.partition("#")[2].strip()
        }
        return CheckResult(outcomes, summary=f"С подписью {len(outcomes)} из {len(ctx.lines)}")
