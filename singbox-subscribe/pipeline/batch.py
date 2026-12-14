"""Разбиение работы на батчи и учёт того, как батч закончился.

Планирование
------------
Полный батч — ``PIPELINE_BATCH_SIZE`` серверов (по умолчанию 100). Если в
очереди осталось меньше, запускать один недобранный батч смысла нет: процесс
sing-box всё равно один, а свободные параллельные слоты простаивают. Поэтому
остаток дробится на несколько меньших батчей — это и есть «внутренняя
фрагментация»:

    131 сервер, батч 100, 3 слота  ->  [100, 15, 16]
     30 серверов, батч 100, 3 слота ->  [10, 10, 10]

У каждого батча свои конфиг, свой порт, свой дедлайн и свой счётчик.

Сбой запуска или сборки конфигурации не меняет доступность сервера.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from enum import Enum


class BatchOutcome(str, Enum):
    """Как закончился батч sing-box."""

    COMPLETED = "completed"
    PARTIAL = "partial"
    NO_RESULTS = "no_results"
    CONFIG_ERROR = "config_error"
    SPAWN_ERROR = "spawn_error"

    @property
    def has_verdicts(self) -> bool:
        """Были ли хоть какие-то вердикты — их нужно записать в базу."""
        return self in (BatchOutcome.COMPLETED, BatchOutcome.PARTIAL)


def plan_batches(
    total: int, batch_size: int, slots: int, *, min_chunk: int = 8,
) -> list[int]:
    """Сколько серверов класть в каждый параллельный батч.

    Возвращает список размеров. Сумма равна ``total`` (если total помещается в
    ``slots` батчей), каждый кусок не больше ``batch_size``.
    """
    if total <= 0 or slots <= 0 or batch_size <= 0:
        return []
    min_chunk = max(1, min(min_chunk, batch_size))
    sizes: list[int] = []
    left = total
    while left > 0 and len(sizes) < slots:
        free = slots - len(sizes)
        if left >= batch_size:
            take = batch_size
        elif free == 1 or left < min_chunk * 2:
            # Дробить больше не на что: забираем всё одним последним батчем.
            take = left
        else:
            # Делим остаток поровну между свободными слотами.
            take = max(min_chunk, left // free)
        take = min(take, left)
        sizes.append(take)
        left -= take
    return sizes


@dataclass
class BatchReport:
    """Учёт одного батча: что запускали, что получили, чем закончилось."""

    index: int
    size: int
    outcome: BatchOutcome = BatchOutcome.NO_RESULTS
    tag_prefix: str = ""
    lines: list[str] = field(default_factory=list)
    #: тег sing-box -> исходная строка прокси
    tag_to_line: dict[str, str] = field(default_factory=dict)
    alive: int = 0
    dead: int = 0
    silent: int = 0
    lines_seen: int = 0
    dns_failures: int = 0
    dial_timeouts: int = 0
    fatal_lines: list[str] = field(default_factory=list)
    unparsable: list[str] = field(default_factory=list)
    elapsed: float = 0.0
    error: str = ""
    attempts: int = 1
    #: строки, которые вернуть в очередь (sing-box о них не сказал ни слова)
    retry_lines: list[str] = field(default_factory=list)
    #: строки, вырезанные из конфига как виновники падения sing-box.
    #: Проверить их нельзя — в очередь не возвращаются, идут в чёрный список.
    pruned_lines: list[str] = field(default_factory=list)
    #: тег sing-box -> вердикт: точная картина «кто ответил, кто нет»
    verdicts: dict = field(default_factory=dict)

    def summary(self) -> str:
        return (
            f"батч {self.index} ({self.size} серв.): "
            f"ответили {self.alive + self.dead}/{self.size} "
            f"(живых {self.alive}, мёртвых {self.dead}), "
            f"не отозвались {self.silent}, {self.outcome.value}, {self.elapsed:.1f}s"
        )

    def as_dict(self) -> dict:
        return {
            "index": self.index,
            "size": self.size,
            "outcome": self.outcome.value,
            "alive": self.alive,
            "dead": self.dead,
            "silent": self.silent,
            "unparsable": len(self.unparsable),
            "pruned": len(self.pruned_lines),
            "retry": len(self.retry_lines),
            "dns_failures": self.dns_failures,
            "dial_timeouts": self.dial_timeouts,
            "lines_seen": self.lines_seen,
            "elapsed": round(self.elapsed, 2),
            "attempts": self.attempts,
            "error": self.error[:200],
        }


class BatchClock:
    """Личный дедлайн батча.

    Время работы оценивается по числу волн параллельных проб sing-box 1.14.
    Заложен запас на запуск процесса и задержки отдельных ответов.
    """

    #: Одновременных проб внутри одного процесса sing-box.
    PROBE_SLOTS = 10
    #: Секунд на одну волну проб (измерено: шаг устойчиво 5 с).
    PROBE_STEP = 5.0
    #: Запас сверх закона. На реальных серверах батч выходит за 5с*N/10
    #: в 1.08-1.34 раза из-за «отстающих», держащих слот после своей волны;
    #: чем крупнее батч, тем лучше они гасятся, но и хвост длиннее.
    HEADROOM = 1.5

    def __init__(self, size: int, *, base_timeout: float, batch_size: int,
                 min_timeout: float = 10.0) -> None:
        self.base = base_timeout
        waves = math.ceil(max(1, size) / self.PROBE_SLOTS)
        self.timeout = (
            min_timeout
            + base_timeout
            + self.PROBE_STEP * self.HEADROOM * waves
        )
        self.started = time.monotonic()

    @property
    def remaining(self) -> float:
        return max(0.0, self.timeout - (time.monotonic() - self.started))

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started
