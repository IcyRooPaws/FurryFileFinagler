"""The artist scan follows each tag rule's exclude_favorite_artists flag, as the tag sort does.

If it doesn't, the two fight over favourite-artist files every run: the tag sort moves them
into a tag folder whose rule allows favourite artists, and the artist scan moves them back.
"""
import os

from fff.sorter.handlers.artist_manager import ArtistManager

BASE = os.path.join('P:', os.sep, 'Pics', 'Tag Sorted')


class _Config:
    def get_tag_sorting_rules(self):
        return [
            {'folder_name': 'By Tag', 'exclude_favorite_artists': False},
            {'folder_name': 'By Artist', 'exclude_favorite_artists': True},
            {'folder_name': 'No Flag'},  # tag sort's default is False: sort by tag
        ]

    def get_tag_sorting_base_dirs(self):
        return {'nsfw_image': BASE}


def _manager():
    manager = object.__new__(ArtistManager)
    manager.config = _Config()
    return manager


def test_rules_allowing_fav_artists_are_skipped_by_the_artist_scan():
    assert _manager()._get_tag_sort_include_dirs() == [
        os.path.join(BASE, 'By Tag'),
        os.path.join(BASE, 'No Flag'),
    ]


def test_rules_excluding_fav_artists_are_scanned_by_the_artist_scan():
    assert _manager()._get_tag_sort_exclude_dirs() == [os.path.join(BASE, 'By Artist')]
