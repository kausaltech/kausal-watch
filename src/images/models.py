from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from wagtail.images.models import AbstractImage, AbstractRendition, Image as WagtailImage, ImageQuerySet

from kausal_common.models.types import ModelManager

from aplans.utils import PlanRelatedModelWithRevision

if TYPE_CHECKING:
    import datetime

    from wagtail.images.models import Filter

    from kausal_common.models.types import FK

    from admin_site.permissions import PlanRelatedCollectionOwnershipPermissionPolicy


def truncate_filename(directories: list[str], filename: str) -> str:
    """
    Join all elements of the list `directories` and the string `filename`.

    It uses a path separator and makes sure the result fits into a Django file field.
    """

    # Storage treats everything from the first dot on as the extension when it renames a clashing
    # file, and shortens only what precedes it. With dots in the stem that may be too little to fit
    # `max_length`, so keep the extension's dot as the only one.
    filename_path = Path(filename)
    filename = filename_path.stem.replace('.', '_') + filename_path.suffix
    # Adapted from wagtail/images/models.py
    full_path = str(Path(*directories, filename))
    if len(full_path) >= 95:
        chars_to_trim = len(full_path) - 94
        filename_path = Path(filename)
        filename = filename_path.stem[:-chars_to_trim] + filename_path.suffix
        full_path = str(Path(*directories, filename))
    return full_path


def insert_date_directory_to_path(path: str, target_dir: str, date: datetime.date | None = None) -> str:
    if not date:
        # The instance may not yet be created, so `date` may be None even if we pass `instance.created_by`
        date = timezone.localdate()
    filename = path.removeprefix(f'{target_dir}/')
    assert filename != path  # otherwise the prefix wasn't there
    date_dir = date.strftime('%Y-%m')
    return truncate_filename([target_dir, date_dir], filename)


if TYPE_CHECKING:

    class AplansImageManager(ModelManager['AplansImage', ImageQuerySet]): ...

else:
    AplansImageManager = ModelManager.from_queryset(ImageQuerySet)


class AplansImage(AbstractImage, PlanRelatedModelWithRevision):
    objects: ClassVar[AplansImageManager] = AplansImageManager()
    _default_manager: ClassVar[AplansImageManager]
    renditions: ClassVar[AplansRenditionManager]

    admin_form_fields = WagtailImage.admin_form_fields + ('image_credit', 'alt_text')

    image_credit: models.CharField[str, str] = models.CharField(
        max_length=254, blank=True, verbose_name=_('Image byline or credits')
    )
    alt_text: models.CharField[str, str] = models.CharField(max_length=254, blank=True, verbose_name=_('Alt text'))

    class Meta:
        verbose_name = _('image')
        verbose_name_plural = _('images')

    @classmethod
    def permission_policy(cls) -> PlanRelatedCollectionOwnershipPermissionPolicy:
        from images.permissions import permission_policy

        return permission_policy

    def get_plans(self):
        from actions.models.plan import Plan

        collections = self.collection.get_ancestors(inclusive=True)
        plans = Plan.objects.filter(root_collection__in=collections)
        return list(plans)

    def get_upload_to(self, filename: str) -> str:
        path = super().get_upload_to(filename)
        return insert_date_directory_to_path(path, 'original_images', self.created_at)

    if TYPE_CHECKING:

        def get_rendition(self, filter: Filter | str) -> AplansRendition: ...  # noqa: A002


if TYPE_CHECKING:

    class AplansRenditionManager(ModelManager['AplansRendition', models.QuerySet['AplansRendition']]): ...

else:
    AplansRenditionManager = ModelManager.from_queryset(models.QuerySet)


class AplansRendition(AbstractRendition):
    image: FK[AplansImage] = models.ForeignKey(AplansImage, related_name='renditions', on_delete=models.CASCADE)
    objects: ClassVar[AplansRenditionManager] = AplansRenditionManager()
    _default_manager: ClassVar[AplansRenditionManager]

    def get_fqdn_attrs(self, request):
        ret = self.attrs_dict.copy()
        ret['src'] = request.build_absolute_uri(ret['src'])
        return ret

    def get_upload_to(self, filename: str) -> str:
        path = super().get_upload_to(filename)
        return insert_date_directory_to_path(path, 'images', self.image.created_at)

    class Meta:
        unique_together = (('image', 'filter_spec', 'focal_point_key'),)
