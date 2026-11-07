"""Forms for the works app (upload page).

The upload form is used for rendering the page and preserving entered values
on validation errors.  Contract messages/codes are produced by
``works.services.uploads.process_upload`` rather than by Django's default
form error strings, so the web view and the JSON API stay consistent.
"""
from __future__ import annotations

from django import forms

from works.models import Work


class UploadWorkForm(forms.Form):
    """Upload form: file, optional title, kind (RU labels), discipline."""

    file = forms.FileField(
        label="Файл работы",
        required=True,
        widget=forms.ClearableFileInput(
            attrs={
                "accept": ".docx,.pdf,application/pdf,"
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "id": "id_file",
            }
        ),
    )
    title = forms.CharField(
        label="Название работы",
        required=False,
        initial="",
        max_length=255,
        widget=forms.TextInput(
            attrs={
                "id": "id_title",
                "maxlength": "255",
                "placeholder": "Необязательно — по имени файла",
                "autocomplete": "off",
            }
        ),
    )
    kind = forms.ChoiceField(
        label="Тип работы",
        choices=Work.KIND_CHOICES,
        initial=Work.Kind.REFERAT,
        required=False,
        widget=forms.Select(attrs={"id": "id_kind"}),
    )
    discipline = forms.CharField(
        label="Дисциплина",
        required=False,
        initial="",
        max_length=255,
        widget=forms.TextInput(
            attrs={
                "id": "id_discipline",
                "maxlength": "255",
                "placeholder": "Например, ОКПО",
                "autocomplete": "off",
            }
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["file"].widget.attrs.setdefault("id", "id_file")
        self.fields["title"].widget.attrs.setdefault("id", "id_title")
        self.fields["kind"].widget.attrs.setdefault("id", "id_kind")
        self.fields["discipline"].widget.attrs.setdefault("id", "id_discipline")


__all__ = ["UploadWorkForm"]
