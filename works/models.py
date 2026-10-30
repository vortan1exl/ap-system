"""Domain models for the prototype (single source of truth).

Field names/types follow docs/MINI_CONTRACT.md exactly. All timestamps are
stored in UTC (USE_TZ=True) and rendered in Europe/Samara.

Convenience helpers are deliberately small; business logic (extraction,
matching, report building, decisions, delivery) lives in the owning app's
services.
"""
import os
import uuid

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import models
from django.db.models import Q
from django.utils import timezone


def format_basis_points(bp) -> str:
    """Format basis points (1 bp = 0.01%) for the Russian UI.

    7800 -> "78%", 7833 -> "78.33%", 10000 -> "100%".
    """
    if bp is None:
        return ""
    bp = int(bp)
    if bp % 100 == 0:
        return f"{bp // 100}%"
    return f"{bp / 100:.2f}".rstrip("0").rstrip(".") + "%"


def work_file_upload_to(instance, filename):
    """Store the original file privately under ``media/works/<uuid>/``."""
    base = os.path.basename(filename or "")
    if not base:
        base = f"file.{getattr(instance, 'file_format', '') or 'bin'}"
    return f"works/{instance.id}/{base}"


class _CheckAccessor:
    """Keep ``Model.check()`` reachable on the class while instances see the
    related object.

    MINI_CONTRACT names the relation ``check`` on both sides: ``Work.check``
    (reverse OneToOne to Check) and ``Match.check`` (FK to Check). A plain
    field/accessor named ``check`` shadows Django's ``Model.check()``
    classmethod and makes ``manage.py check`` fail with ``models.E020``.

    This descriptor returns Django's original ``Model.check`` bound method
    when accessed on the class (so system checks still run for the model) and
    delegates to Django's real relation descriptor when accessed on an
    instance (so ``work.check`` / ``match.check`` behave normally).
    """

    def __init__(self, related_descriptor):
        self._related = related_descriptor

    def __get__(self, instance, owner=None):
        if instance is None:
            owner = owner or models.Model
            return models.Model.check.__func__.__get__(owner, type(owner))
        return self._related.__get__(instance, owner)

    def __set__(self, instance, value):
        return self._related.__set__(instance, value)

    def __delete__(self, instance):
        raise AttributeError("can't delete attribute")


class Work(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "В очереди"
        EXTRACTED = "extracted", "Текст извлечён"
        CHECKING = "checking", "Проверяется"
        CHECKED = "checked", "Проверено"
        FAILED = "failed", "Ошибка проверки"

    class Kind(models.TextChoices):
        REFERAT = "referat", "Реферат"
        COURSEWORK = "coursework", "Курсовая работа"
        THESIS = "thesis", "Дипломная работа"

    class Format(models.TextChoices):
        DOCX = "docx", "DOCX"
        PDF = "pdf", "PDF"

    STATUS_CHOICES = Status.choices
    STATUS_LABELS = dict(Status.choices)
    KIND_CHOICES = Kind.choices
    KIND_LABELS = dict(Kind.choices)
    FORMAT_CHOICES = Format.choices
    FORMAT_LABELS = dict(Format.choices)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="Автор",
        on_delete=models.CASCADE,
        related_name="works",
    )
    group = models.ForeignKey(
        "accounts.StudyGroup",
        verbose_name="Учебная группа",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="works",
        help_text="Группа фиксируется на момент подачи работы.",
    )
    title = models.CharField("Название", max_length=255)
    kind = models.CharField(
        "Тип работы",
        max_length=16,
        choices=Kind.choices,
        default=Kind.REFERAT,
    )
    discipline = models.CharField(
        "Дисциплина", max_length=255, blank=True, default=""
    )
    file_name = models.CharField("Имя файла", max_length=255)
    file_format = models.CharField(
        "Формат",
        max_length=8,
        choices=Format.choices,
        default=Format.DOCX,
    )
    size = models.PositiveIntegerField("Размер, байт", default=0)
    file = models.FileField(
        "Файл",
        upload_to=work_file_upload_to,
        max_length=500,
        blank=True,
        default="",
        help_text="Приватный путь в media/works/<uuid>/; напрямую не публикуется.",
    )
    sha256 = models.CharField("SHA-256", max_length=64, blank=True, default="")
    created_at = models.DateTimeField("Создана", auto_now_add=True)
    status = models.CharField(
        "Статус",
        max_length=16,
        choices=Status.choices,
        default=Status.QUEUED,
        db_index=True,
    )
    extracted_text = models.TextField("Извлечённый текст", blank=True, default="")
    page_count = models.PositiveIntegerField(
        "Число страниц", null=True, blank=True
    )
    page_count_estimated = models.BooleanField(
        "Число страниц оценено", default=False
    )
    char_count = models.PositiveIntegerField("Число символов", default=0)
    error_code = models.CharField(
        "Код ошибки", max_length=64, blank=True, default=""
    )
    error_message = models.TextField("Сообщение об ошибке", blank=True, default="")
    status_changed_at = models.DateTimeField("Изменён статус", auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Работа"
        verbose_name_plural = "Работы"

    def save(self, *args, **kwargs):
        # ``status_changed_at`` is auto_now; make sure a save with
        # ``update_fields=['status', ...]`` also bumps it.
        self.status_changed_at = timezone.now()
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = list(update_fields)
            if "status_changed_at" not in update_fields:
                update_fields.append("status_changed_at")
            kwargs["update_fields"] = update_fields
        super().save(*args, **kwargs)

    # --- Display helpers --------------------------------------------------
    @property
    def status_display(self) -> str:
        override = self.__dict__.get("_status_display_override")
        if override is not None:
            return override
        return self.get_status_display()

    @status_display.setter
    def status_display(self, value):
        self.__dict__["_status_display_override"] = value

    @property
    def kind_display(self) -> str:
        override = self.__dict__.get("_kind_display_override")
        if override is not None:
            return override
        return self.get_kind_display()

    @kind_display.setter
    def kind_display(self, value):
        self.__dict__["_kind_display_override"] = value

    @property
    def format_display(self) -> str:
        return self.get_file_format_display()

    def get_decision_label(self) -> str:
        """Label of the admission state, separate from the processing status."""
        try:
            decision = self.decision
        except ObjectDoesNotExist:
            return "Ожидает решения"
        return decision.get_decision_display()

    @property
    def decision_label(self) -> str:
        override = self.__dict__.get("_decision_label_override")
        if override is not None:
            return override
        if not self.pk:
            return "Ожидает решения"
        return self.get_decision_label()

    @decision_label.setter
    def decision_label(self, value):
        self.__dict__["_decision_label_override"] = value

    def __str__(self):
        return f"{self.title} ({self.file_name})"


class Source(models.Model):
    code = models.CharField("Код источника", max_length=64, unique=True)
    title = models.CharField("Название", max_length=255)
    url = models.CharField("Ссылка", max_length=500, blank=True, default="")
    is_active = models.BooleanField("Активен", default=True, db_index=True)
    created_at = models.DateTimeField("Создан", auto_now_add=True)

    class Meta:
        ordering = ["code"]
        verbose_name = "Источник"
        verbose_name_plural = "Источники"

    @property
    def latest_version(self):
        """Latest SourceVersion (highest version number) or None."""
        return self.versions.order_by("-version").first()

    def __str__(self):
        return f"{self.code} — {self.title}"


class SourceVersion(models.Model):
    source = models.ForeignKey(
        Source,
        verbose_name="Источник",
        on_delete=models.CASCADE,
        related_name="versions",
    )
    version = models.PositiveIntegerField("Версия", default=1)
    text = models.TextField("Текст")
    sha256 = models.CharField("SHA-256", max_length=64)
    created_at = models.DateTimeField("Создана", auto_now_add=True)

    class Meta:
        ordering = ["source__code", "version"]
        verbose_name = "Версия источника"
        verbose_name_plural = "Версии источников"
        constraints = [
            models.UniqueConstraint(
                fields=["source", "sha256"], name="sourceversion_unique_source_sha"
            ),
        ]

    def save(self, *args, **kwargs):
        # Immutable after creation: the version text/hash must never be edited.
        if not self._state.adding and self.pk is not None:
            raise ValueError("SourceVersion неизменяема после создания")
        super().save(*args, **kwargs)

    @property
    def source_code(self) -> str:
        return self.source.code

    def __str__(self):
        return f"{self.source.code} v{self.version}"


class Fragment(models.Model):
    """A paragraph/sentence of a work or of a source version.

    Exactly one of ``work`` / ``source_version`` must be set (DB constraint).
    Offsets are character positions in the original text.
    """

    work = models.ForeignKey(
        Work,
        verbose_name="Работа",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="fragments",
    )
    source_version = models.ForeignKey(
        SourceVersion,
        verbose_name="Версия источника",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="fragments",
    )
    ordinal = models.PositiveIntegerField("Порядковый номер", default=0)
    raw = models.TextField("Исходный текст")
    normalized = models.TextField("Нормализованный текст", blank=True, default="")
    start_offset = models.PositiveIntegerField("Начало, символ", default=0)
    end_offset = models.PositiveIntegerField("Конец, символ", default=0)

    class Meta:
        ordering = ["ordinal", "id"]
        verbose_name = "Фрагмент"
        verbose_name_plural = "Фрагменты"
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(work__isnull=False, source_version__isnull=True)
                    | Q(work__isnull=True, source_version__isnull=False)
                ),
                name="fragment_exactly_one_owner",
            ),
        ]
        indexes = [
            models.Index(
                fields=["work", "ordinal"], name="fragment_work_ordinal_idx"
            ),
            models.Index(
                fields=["source_version", "ordinal"],
                name="fragment_source_ordinal_idx",
            ),
        ]

    def __str__(self):
        owner = f"work:{self.work_id}" if self.work_id else f"src:{self.source_version_id}"
        return f"Fragment {owner} #{self.ordinal}"


class Shingle(models.Model):
    """A 5-word sliding window of a source version (source tokens only)."""

    source_version = models.ForeignKey(
        SourceVersion,
        verbose_name="Версия источника",
        on_delete=models.CASCADE,
        related_name="shingles",
    )
    position = models.PositiveIntegerField("Позиция, токен", default=0)
    hash = models.CharField("Хэш", max_length=64, db_index=True)

    class Meta:
        verbose_name = "Шингл"
        verbose_name_plural = "Шинглы"
        constraints = [
            models.UniqueConstraint(
                fields=["source_version", "position", "hash"],
                name="shingle_unique_source_pos_hash",
            ),
        ]

    def __str__(self):
        return f"Shingle {self.source_version_id}@{self.position}:{self.hash[:8]}"


class Check(models.Model):
    work = models.OneToOneField(
        Work,
        verbose_name="Работа",
        on_delete=models.CASCADE,
        related_name="check",
    )
    algorithm_version = models.CharField(
        "Версия алгоритма", max_length=32, default="proto-1"
    )
    source_snapshot = models.JSONField(
        "Снимок источников", default=list, blank=True
    )
    started_at = models.DateTimeField("Начата", default=timezone.now)
    finished_at = models.DateTimeField("Завершена", null=True, blank=True)
    tokens_n = models.PositiveIntegerField("Токенов в работе (N)", default=0)
    covered_c = models.PositiveIntegerField("Покрыто токенов (C)", default=0)
    borrowed_bp = models.PositiveIntegerField("Заимствовано, б.п.", default=0)
    uniqueness_bp = models.PositiveIntegerField(
        "Уникальность, б.п.", default=10000
    )

    class Meta:
        verbose_name = "Проверка"
        verbose_name_plural = "Проверки"

    @property
    def uniqueness_percent(self) -> float:
        return self.uniqueness_bp / 100

    @property
    def borrowed_percent(self) -> float:
        return self.borrowed_bp / 100

    @property
    def uniqueness_display(self) -> str:
        return format_basis_points(self.uniqueness_bp)

    @property
    def borrowed_display(self) -> str:
        return format_basis_points(self.borrowed_bp)

    @property
    def is_finished(self) -> bool:
        return self.finished_at is not None

    def __str__(self):
        return f"Check {self.work_id} [{self.uniqueness_bp} bp]"


class Match(models.Model):
    class Kind(models.TextChoices):
        EXACT = "exact", "Прямое совпадение"
        PARAPHRASE = "paraphrase", "Предполагаемое перефразирование"

    KIND_CHOICES = Kind.choices
    KIND_LABELS = dict(Kind.choices)

    check = models.ForeignKey(
        Check,
        verbose_name="Проверка",
        on_delete=models.CASCADE,
        related_name="matches",
    )
    source_version = models.ForeignKey(
        SourceVersion,
        verbose_name="Версия источника",
        on_delete=models.CASCADE,
        related_name="matches",
    )
    # Half-open token intervals [start, end), zero-based.
    work_start = models.PositiveIntegerField("Начало в работе, токен", default=0)
    work_end = models.PositiveIntegerField("Конец в работе, токен", default=0)
    source_start = models.PositiveIntegerField("Начало в источнике, токен", default=0)
    source_end = models.PositiveIntegerField("Конец в источнике, токен", default=0)
    kind = models.CharField(
        "Тип совпадения", max_length=16, choices=Kind.choices, default=Kind.EXACT
    )
    similarity = models.FloatField("Сходство", null=True, blank=True)
    included = models.BooleanField("Учтено", default=True)
    source_share_bp = models.PositiveIntegerField("Доля источника, б.п.", default=0)
    work_quote = models.TextField("Цитата из работы", blank=True, default="")
    source_quote = models.TextField("Цитата из источника", blank=True, default="")

    class Meta:
        ordering = ["work_start", "source_start", "id"]
        verbose_name = "Совпадение"
        verbose_name_plural = "Совпадения"

    @property
    def work_span(self):
        return (self.work_start, self.work_end)

    @property
    def source_span(self):
        return (self.source_start, self.source_end)

    @property
    def source_code(self) -> str:
        return self.source_version.source.code

    def __str__(self):
        return (
            f"Match {self.kind} work[{self.work_start}:{self.work_end}) "
            f"-> {self.source_version_id}[{self.source_start}:{self.source_end})"
        )


# See _CheckAccessor: keep Model.check() working on the classes while
# ``work.check`` / ``match.check`` stay usable related-object accessors.
Work.check = _CheckAccessor(Work.__dict__["check"])
Match.check = _CheckAccessor(Match.__dict__["check"])


class Decision(models.Model):
    class Choice(models.TextChoices):
        ADMITTED = "admitted", "Допущена к защите"
        REVISION_REQUIRED = "revision_required", "На доработку"

    DECISION_CHOICES = Choice.choices
    DECISION_LABELS = dict(Choice.choices)

    work = models.OneToOneField(
        Work,
        verbose_name="Работа",
        on_delete=models.CASCADE,
        related_name="decision",
    )
    teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="Преподаватель",
        on_delete=models.PROTECT,
        related_name="decisions",
    )
    decision = models.CharField(
        "Решение", max_length=20, choices=Choice.choices
    )
    comment = models.TextField("Комментарий", blank=True, default="")
    created_at = models.DateTimeField("Создано", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)
    revision = models.PositiveIntegerField("Ревизия", default=1)

    class Meta:
        verbose_name = "Решение"
        verbose_name_plural = "Решения"

    def __str__(self):
        return f"Decision {self.work_id}: {self.decision} (rev {self.revision})"


class Delivery(models.Model):
    class State(models.TextChoices):
        PENDING = "pending", "Ожидает отправки"
        DELIVERED = "delivered", "Передано"
        FAILED = "failed", "Ошибка отправки"

    STATE_CHOICES = State.choices
    STATE_LABELS = dict(State.choices)

    work = models.ForeignKey(
        Work,
        verbose_name="Работа",
        on_delete=models.CASCADE,
        related_name="deliveries",
    )
    revision = models.PositiveIntegerField("Ревизия", default=1)
    snapshot = models.JSONField("Снимок", default=dict, blank=True)
    attempts = models.PositiveIntegerField("Попыток", default=0)
    next_attempt = models.DateTimeField("Следующая попытка", null=True, blank=True)
    state = models.CharField(
        "Состояние", max_length=16, choices=State.choices, default=State.PENDING
    )
    last_http = models.IntegerField("Последний HTTP-код", null=True, blank=True)
    created_at = models.DateTimeField("Создано", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    class Meta:
        verbose_name = "Доставка"
        verbose_name_plural = "Доставки"
        constraints = [
            models.UniqueConstraint(
                fields=["work", "revision"], name="delivery_unique_work_revision"
            ),
        ]

    @property
    def idempotency_key(self) -> str:
        """Stable Idempotency-Key for the mock IS: ``<work_id>:<revision>``."""
        return f"{self.work_id}:{self.revision}"

    def __str__(self):
        return f"Delivery {self.work_id} rev {self.revision}: {self.state}"


# Module-level aliases for convenience (e.g. for admin/choices consumers).
WorkStatus = Work.Status
WorkKind = Work.Kind
WorkFormat = Work.Format
MatchKind = Match.Kind
DecisionValue = Decision.Choice
DeliveryState = Delivery.State
