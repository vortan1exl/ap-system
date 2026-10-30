"""Accounts domain models: StudyGroup and the custom User.

Access rules (MINI_CONTRACT):
- anonymous: no works;
- student: only own works;
- teacher: works of the groups they teach (``user.teaches``);
- staff/superuser: all works.

The helper methods below are the single source of truth for that filtering;
views should call ``user.visible_works()`` / ``user.can_view_work(work)``
instead of re-implementing the rules.
"""
from django.contrib.auth.models import AbstractUser
from django.db import models


class StudyGroup(models.Model):
    code = models.CharField("Код группы", max_length=32, unique=True)
    title = models.CharField("Название", max_length=255, blank=True, default="")

    class Meta:
        ordering = ["code"]
        verbose_name = "Учебная группа"
        verbose_name_plural = "Учебные группы"

    def __str__(self):
        return f"{self.code} — {self.title}" if self.title else self.code


class User(AbstractUser):
    class Role(models.TextChoices):
        STUDENT = "student", "Студент"
        TEACHER = "teacher", "Преподаватель"

    ROLE_CHOICES = Role.choices
    ROLE_LABELS = dict(Role.choices)

    role = models.CharField(
        "Роль",
        max_length=16,
        choices=Role.choices,
        default=Role.STUDENT,
        db_index=True,
    )
    study_group = models.ForeignKey(
        StudyGroup,
        verbose_name="Учебная группа",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="students",
    )
    teaches = models.ManyToManyField(
        StudyGroup,
        verbose_name="Закреплённые группы",
        blank=True,
        related_name="teachers",
    )

    class Meta:
        verbose_name = "Пользователь"
        verbose_name_plural = "Пользователи"

    # --- Role helpers -----------------------------------------------------
    @property
    def is_student(self) -> bool:
        return self.role == self.Role.STUDENT

    @property
    def is_teacher(self) -> bool:
        return self.role == self.Role.TEACHER

    @property
    def is_staff_role(self) -> bool:
        """True for staff/superuser accounts (managed by is_staff/is_superuser)."""
        return bool(self.is_staff or self.is_superuser)

    @property
    def is_teacher_like(self) -> bool:
        """Teacher or staff: used for the teacher cabinet redirect."""
        return bool(self.is_teacher or self.is_staff_role)

    @property
    def display_name(self) -> str:
        full_name = (self.get_full_name() or "").strip()
        return full_name or self.username

    def get_role_display(self) -> str:  # pragma: no cover - Django generates it
        return self.ROLE_LABELS.get(self.role, self.role)

    # --- Access helpers ---------------------------------------------------
    def visible_works(self):
        """Queryset of works this user is allowed to see.

        Returns an empty queryset for anonymous users. Import is lazy to avoid
        a circular import between accounts and works.
        """
        from works.models import Work

        if not self.is_authenticated:
            return Work.objects.none()
        if self.is_staff_role:
            return Work.objects.all()
        if self.is_teacher:
            return Work.objects.filter(group__in=self.teaches.all())
        return Work.objects.filter(author=self)

    def can_view_work(self, work) -> bool:
        """True if the user may read the given work object."""
        if not self.is_authenticated or work is None:
            return False
        if self.is_staff_role:
            return True
        if self.is_teacher:
            return work.group_id is not None and self.teaches.filter(
                pk=work.group_id
            ).exists()
        return work.author_id == self.pk

    def can_decide_work(self, work) -> bool:
        """True if the user may save a decision on the given work."""
        if not self.is_authenticated or work is None:
            return False
        if self.is_staff_role:
            return True
        if not self.is_teacher:
            return False
        return work.group_id is not None and self.teaches.filter(
            pk=work.group_id
        ).exists()

    def __str__(self):
        name = (self.get_full_name() or "").strip()
        return f"{name} ({self.username})" if name else self.username
