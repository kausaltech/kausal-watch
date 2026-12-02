from __future__ import annotations

from pathlib import PurePath

import pytest

from images.models import truncate_filename
from images.tests.factories import AplansImageFactory

pytestmark = pytest.mark.django_db

# A heading number in front of a long title, as people name their images
DOTTED_NAME = '6.7. Networking with central knowledge holders 123456789 Stock Photographer stock.example.com.jpeg'


def test_truncate_filename_leaves_a_single_dot_before_the_extension():
    path = truncate_filename(['original_images', '2026-12'], '6.7._Networking.jpeg')
    assert PurePath(path).suffixes == ['.jpeg']
    assert path == 'original_images/2026-12/6_7__Networking.jpeg'


def test_second_image_with_long_dotted_name_gets_an_available_name():
    """
    Storage only shortens the part before the first dot when it renames a clashing file.

    A name with dots in its stem left too little of it to shorten, so the clash raised
    `SuspiciousFileOperation`. Copying a plan saves every image under its source's name, so it
    clashes whenever the plan holds the same image twice or its images were uploaded this month.
    """
    first = AplansImageFactory.create(file__filename=DOTTED_NAME)
    second = AplansImageFactory.create(file__filename=DOTTED_NAME)
    assert first.file.name != second.file.name
    assert len(second.file.name) <= 100
