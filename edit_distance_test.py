import json
import os
import unittest

import edit_distance
import hockey_calendar as HC


class EditDistanceTest(unittest.TestCase):
    def _ow_options(self, **kwargs):
        return edit_distance.Options(
            edit_distance_type=edit_distance.Options.WORD,
            char_distance_type=edit_distance.Options.CHAR_KEYBORAD_DISTANCE,
            **kwargs,
        )

    def test_simple_char_equality(self):
        opts = edit_distance.Options(
            edit_distance_type=edit_distance.Options.SIMPLE,
            char_distance_type=edit_distance.Options.CHAR_EQUALITY,
        )
        self.assertEqual(edit_distance.compute('Reinhardt', 'rein', opts), 0)
        self.assertEqual(edit_distance.compute('Reinhardt', 'hard', opts), 0)
        self.assertEqual(edit_distance.compute('Reinhardt', 'reim', opts), 1)
        self.assertEqual(edit_distance.compute('Reinhardt', '', opts), 0.0)
        self.assertEqual(edit_distance.compute('', 'rein', opts), 0.0)

    def test_word_alignment_and_keyboard_proximity(self):
        opts = self._ow_options()
        # Word-aligned matches score 0
        self.assertEqual(edit_distance.compute('Watchpoint: Gibraltar', 'gibraltar', opts), 0.0)
        self.assertEqual(edit_distance.compute('Circuit Royal', 'royal', opts), 0.0)
        self.assertEqual(edit_distance.compute('Circuit Royal', 'Circuit Royal', opts), 0.0)

        # Adjacent keyboard typo ('s' next to 'a') scores closer than distant key ('p')
        near_typo = edit_distance.compute('Ana', 'sna', opts)
        far_typo = edit_distance.compute('Ana', 'pna', opts)
        self.assertGreater(near_typo, 0.0)
        self.assertLess(near_typo, far_typo)

    def test_ignore_punctuation_improves_match(self):
        opts = self._ow_options()

        # Core pain point: "kings" matches "King's Row" with 0.0
        self.assertEqual(edit_distance.compute("King's Row", 'kings', opts), 0.0)
        # Exact punctuation still scores 0.0 as well
        self.assertEqual(edit_distance.compute("King's Row", "king's", opts), 0.0)

        # Other OW punctuation cases
        self.assertEqual(edit_distance.compute('D.Va', 'dva', opts), 0.0)
        self.assertEqual(edit_distance.compute('Soldier: 76', 'soldier 76', opts), 0.0)
        self.assertEqual(edit_distance.compute('Watchpoint: Gibraltar', 'watchpoint gibraltar', opts), 0.0)
        self.assertEqual(edit_distance.compute('B.O.B. Jr.', 'bob jr', opts), 0.0)
        self.assertEqual(edit_distance.compute("It's a(nother) trap!", 'its another', opts), 0.0)
        self.assertEqual(edit_distance.compute('Self-care', 'selfcare', opts), 0.0)
        self.assertEqual(edit_distance.compute('Self-care', 'self care', opts), 0.0)

        # PWHL hyphenated player names
        self.assertEqual(edit_distance.compute('Britta Curl-Salemme', 'salemme', opts), 0.0)
        self.assertEqual(edit_distance.compute('Britta Curl-Salemme', 'curl-salemme', opts), 0.0)
        self.assertEqual(edit_distance.compute('Ann-Renée Desbiens', 'renee', opts), 0.0)

        # Punctuation-only query should NOT falsely match as 0.0
        self.assertGreater(edit_distance.compute("King's Row", '!', opts), 0.0)

        # Opting out of ignore_punctuation_if_better preserves original penalty
        strict_opts = self._ow_options(ignore_punctuation_if_better=False)
        self.assertGreater(edit_distance.compute("King's Row", 'kings', strict_opts), 0.0)

    def test_kings_ranks_first_among_all_ow_maps(self):
        data_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'overwatch_data.json')
        with open(data_path, 'r', encoding='utf-8') as f:
            maps = json.load(f)['MAPS']

        opts = self._ow_options()
        ranked = sorted(maps, key=lambda m: (edit_distance.compute(m, 'kings', opts), m))
        self.assertEqual(ranked[0], "King's Row")
        self.assertEqual(edit_distance.compute(ranked[0], 'kings', opts), 0.0)

    def test_accents_and_special_latin_characters(self):
        opts = self._ow_options()
        self.assertEqual(edit_distance.compute('Lúcio', 'lucio', opts), 0.0)
        self.assertEqual(edit_distance.compute('Torbjörn', 'torbjorn', opts), 0.0)
        self.assertEqual(edit_distance.compute('Paraíso', 'paraiso', opts), 0.0)
        self.assertEqual(edit_distance.compute('Esperança', 'esperanca', opts), 0.0)
        self.assertEqual(edit_distance.compute('Grímsvötn', 'grimsvotn', opts), 0.0)
        self.assertEqual(edit_distance.compute('Lille Fælde', 'faelde', opts), 0.0)
        self.assertEqual(edit_distance.compute('Montréal Victoire', 'montreal', opts), 0.0)

    def test_case_sensitivity_option(self):
        opts = edit_distance.Options(
            edit_distance_type=edit_distance.Options.SIMPLE,
            char_distance_type=edit_distance.Options.CHAR_EQUALITY,
            ignore_case=False,
        )
        self.assertEqual(edit_distance.compute('Ana', 'ana', opts), 1)
        self.assertEqual(edit_distance.compute('Ana', 'Ana', opts), 0)

    def test_all_ow_and_pwhl_characters_covered_in_keyboard_map(self):
        data_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'overwatch_data.json')
        with open(data_path, 'r', encoding='utf-8') as f:
            ow = json.load(f)

        all_names = list(ow['MAPS']) + list(ow['HEROES'].keys())
        for powers in ow['STADIUM_HEROES'].values():
            all_names.extend(powers)
        all_names.extend(HC.PWHL_TEAM_DISPLAY_NAMES.values())
        all_names.extend([
            'Ann-Renée Desbiens',
            'Britta Curl-Salemme',
            'Marie-Philip Poulin',
            "Lee's Family Forum | Henderson",
            'Lille Fælde',
        ])

        opts = self._ow_options()
        missing = {}
        for name in all_names:
            proc = opts.preprocess(name)
            for ch in proc:
                if ch not in edit_distance._CHAR_KEYBOARD_POSITION:
                    missing.setdefault(ch, []).append(name)
            # Every name must match itself with 0.0 distance
            self.assertEqual(edit_distance.compute(name, name, opts), 0.0, f'Self-match failed for {name!r}')

        self.assertEqual(missing, {}, f'Characters missing from _CHAR_KEYBOARD_POSITION: {missing}')


if __name__ == '__main__':
    unittest.main(verbosity=2)
