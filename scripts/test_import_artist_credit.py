import unittest

import yaml

from fetch_new_mixes import build_stub, resolve_artist_field


class ArtistCreditTests(unittest.TestCase):
    def set_front_matter(self, artist, account, name, slug):
        mix = dict(url=f'https://www.mixcloud.com/{account}/{slug}/', name=name,
                   slug=slug, created='2026-12-16', tags=['House'], description='')
        artists = resolve_artist_field(artist, mix, {'double-o-7', 'otterloser', 'otomiru', 'px', 'meowmix'})
        return yaml.safe_load(build_stub(mix, artists, {'genres': ['House']}).split('---', 2)[1])

    def test_duo_first_then_both_members_for_either_members_upload(self):
        for artist, account, name, slug in (
            ('Otomiru', 'otomirumusic', 'Double-O 7 at MFF', 'double-o-7-at-mff'),
            ('Otterloser', 'otterloser', 'Double 0-7 at FWA', 'double-07-at-fwa'),
        ):
            with self.subTest(account=account):
                self.assertEqual(self.set_front_matter(artist, account, name, slug)['artists'],
                                 ['double-o-7', 'otterloser', 'otomiru'])

    def test_solo_upload_keeps_solo_credit(self):
        self.assertEqual(self.set_front_matter('Otomiru', 'otomirumusic', 'Solo set', 'solo-set')['artists'],
                         ['otomiru'])

    def test_unrelated_account_does_not_get_duo_credit_from_title_alone(self):
        self.assertEqual(self.set_front_matter('Other', 'other', 'Double-O 7 tribute', 'double-o-7-tribute')['artists'],
                         ['Other'])

    def test_existing_meowmix_resolution_is_unchanged(self):
        self.assertEqual(self.set_front_matter('Px', 'pixel_p1x3l', 'MeowMix', 'meowmix')['artists'],
                         ['meowmix'])
