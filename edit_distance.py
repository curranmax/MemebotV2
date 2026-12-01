import logging
import re
import unicodedata

_CHAR_KEYBOARD_POSITION = {
    'q': (1.5, 3.0),
    'w': (2.5, 3.0),
    'e': (3.5, 3.0),
    'r': (4.5, 3.0),
    't': (5.5, 3.0),
    'y': (6.5, 3.0),
    'u': (7.5, 3.0),
    'i': (8.5, 3.0),
    'o': (9.5, 3.0),
    'p': (10.5, 3.0),

    'a': (2.0, 2.0),
    's': (3.0, 2.0),
    'd': (4.0, 2.0),
    'f': (5.0, 2.0),
    'g': (6.0, 2.0),
    'h': (7.0, 2.0),
    'j': (8.0, 2.0),
    'k': (9.0, 2.0),
    'l': (10.0, 2.0),

    'z': (2.5, 1.0),
    'x': (3.5, 1.0),
    'c': (4.5, 1.0),
    'v': (5.5, 1.0),
    'b': (6.5, 1.0),
    'n': (7.5, 1.0),
    'm': (8.5, 1.0),

    ' ': (5.5, 0.0),

    '1': (1.0, 4.0),
    '2': (2.0, 4.0),
    '3': (3.0, 4.0),
    '4': (4.0, 4.0),
    '5': (5.0, 4.0),
    '6': (6.0, 4.0),
    '7': (7.0, 4.0),
    '8': (8.0, 4.0),
    '9': (9.0, 4.0),
    '0': (10.0, 4.0),

    '\'': (12.0, 2.0),
    '"': (12.0, 2.0),
    ',': (9.5, 1.0),
    '.': (10.5, 1.0),
    '/': (11.5, 1.0),
    '?': (11.5, 1.0),
    '!': (1.0, 4.0),
    '@': (2.0, 4.0),
    '#': (3.0, 4.0),
    '$': (4.0, 4.0),
    '%': (5.0, 4.0),
    '&': (7.0, 4.0),
    '*': (8.0, 4.0),
    '(': (9.0, 4.0),
    ')': (10.0, 4.0),
    '-': (11.0, 4.0),
    '_': (11.0, 4.0),
    '=': (12.0, 4.0),
    '+': (12.0, 4.0),
    ';': (11.0, 2.0),
    ':': (11.0, 2.0),
    '|': (13.5, 3.0),

    # Non-NFD-decomposing Latin characters (e.g. "Lille Fælde") if ignore_accents=False
    'æ': (2.0, 2.0),
    'œ': (9.5, 3.0),
    'ø': (9.5, 3.0),
    'ß': (3.0, 2.0),
    'đ': (4.0, 2.0),
    'ł': (10.0, 2.0),
}

_CHAR_KEYBOARD_DISTANCE = {
    (c1, c2): ((pos1[0] - pos2[0]) ** 2 + (pos1[1] - pos2[1]) ** 2) ** 0.5
    for c1, pos1 in _CHAR_KEYBOARD_POSITION.items()
    for c2, pos2 in _CHAR_KEYBOARD_POSITION.items()
}

# Value used if a character isn't in _CHAR_KEYBOARD_POSITION (also used when comparing to None).
_CHAR_KEYBOARD_UNKNOWN_DIST = 10.0

_SPECIAL_CHAR_REPLACEMENTS = str.maketrans({
    'æ': 'ae',
    'Æ': 'AE',
    'œ': 'oe',
    'Œ': 'OE',
    'ø': 'o',
    'Ø': 'O',
    'ß': 'ss',
    'đ': 'd',
    'Đ': 'D',
    'ł': 'l',
    'Ł': 'L',
    '’': "'",
    '‘': "'",
    '“': '"',
    '”': '"',
    '–': '-',
    '—': '-',
})


def remove_accents(char_or_string: str) -> str:
    # Expand non-NFD-decomposing Latin characters (e.g., æ -> ae) and normalize curly quotes/dashes
    expanded = char_or_string.translate(_SPECIAL_CHAR_REPLACEMENTS)
    # 'NFD' separates characters into their base character and their accent
    normalized = unicodedata.normalize('NFD', expanded)
    # Filter out anything that is a 'Mn' (Mark, Nonspacing - i.e., an accent)
    return ''.join(c for c in normalized if unicodedata.category(c) != 'Mn')


def _is_punctuation(c: str) -> bool:
    return unicodedata.category(c).startswith('P')


def strip_punctuation(v: str) -> str:
    """Remove punctuation characters and collapse repeated whitespace."""
    cleaned = ''.join(c for c in v if not _is_punctuation(c))
    return re.sub(r'\s+', ' ', cleaned).strip()


def punctuation_to_space(v: str) -> str:
    """Replace punctuation characters with spaces and collapse repeated whitespace."""
    cleaned = ''.join(' ' if _is_punctuation(c) else c for c in v)
    return re.sub(r'\s+', ' ', cleaned).strip()


class Options:
    # Algo type
    SIMPLE = '_simple'
    WORD = '_word'
    # TODO Add a hybrid method that is _simple but applies different weights if the words align vs. not
    # TODO Add an earth mover distance that can allow up to k gaps in between the words.

    # Character distance type
    CHAR_EQUALITY = '_char_equality'
    CHAR_KEYBORAD_DISTANCE = '_char_keyboard_distance'
    CHAR_KEYBOARD_DISTANCE = CHAR_KEYBORAD_DISTANCE

    def __init__(
        self,
        edit_distance_type: str = SIMPLE,
        char_distance_type: str = CHAR_EQUALITY,
        ignore_case: bool = True,
        ignore_accents: bool = True,
        ignore_punctuation_if_better: bool = True,
    ):
        self.edit_distance_type = edit_distance_type
        self.char_distance_type = char_distance_type

        self.ignore_case = ignore_case
        self.ignore_accents = ignore_accents
        self.ignore_punctuation_if_better = ignore_punctuation_if_better

    def preprocess(self, v: str) -> str:
        if self.ignore_case:
            v = v.lower()
        if self.ignore_accents:
            v = remove_accents(v)
        return v

    def characterDistance(self, c1: str | None, c2: str | None) -> float:
        if self.char_distance_type == Options.CHAR_EQUALITY:
            if c1 == c2:
                return 0
            return 1
        elif self.char_distance_type == Options.CHAR_KEYBORAD_DISTANCE:
            if c1 is not None:
                c1 = c1.lower()
            if c2 is not None:
                c2 = c2.lower()
            if c1 is not None and c1 == c2 and c1 in _CHAR_KEYBOARD_POSITION:
                return 0.0
            if c1 not in _CHAR_KEYBOARD_POSITION or c2 not in _CHAR_KEYBOARD_POSITION:
                if c1 is not None and c1 not in _CHAR_KEYBOARD_POSITION:
                    logging.warning(f'Unknown character: "{c1}"')
                if c2 is not None and c2 not in _CHAR_KEYBOARD_POSITION:
                    logging.warning(f'Unknown character: "{c2}"')
                if c1 is not None and c1 == c2:
                    return 0.0
                return _CHAR_KEYBOARD_UNKNOWN_DIST
            if (c1, c2) not in _CHAR_KEYBOARD_DISTANCE:
                raise Exception(
                    f'Both characters are in _CHAR_KEYBOARD_POSITION, '
                    f'but combo is not in _CHAR_KEYBOARD_DISTANCE: "{c1}", "{c2}"'
                )
            return _CHAR_KEYBOARD_DISTANCE[(c1, c2)]
        raise Exception(f'Unknown char distance type: {self.char_distance_type}')


def _compute_preprocessed(v1: str, v2: str, options: Options) -> float:
    if options.edit_distance_type == Options.SIMPLE:
        return _simple(v1, v2, options)
    elif options.edit_distance_type == Options.WORD:
        return _word(v1, v2, options)
    raise Exception(f'Unknown edit distance type: {options.edit_distance_type}')


def compute(v1: str, v2: str, options: Options | None = None) -> float:
    if options is None:
        options = Options()
    v1_proc = options.preprocess(v1)
    v2_proc = options.preprocess(v2)
    if len(v1_proc) == 0 or len(v2_proc) == 0:
        return 0.0

    best = _compute_preprocessed(v1_proc, v2_proc, options)
    if best == 0 or not options.ignore_punctuation_if_better:
        return best

    # Try ignoring punctuation (both stripped and replaced with spaces) if it improves the match
    candidates = [
        (strip_punctuation(v1_proc), strip_punctuation(v2_proc)),
        (punctuation_to_space(v1_proc), punctuation_to_space(v2_proc)),
    ]
    seen = {(v1_proc, v2_proc)}
    for cand_v1, cand_v2 in candidates:
        if not cand_v1 or not cand_v2 or (cand_v1, cand_v2) in seen:
            continue
        seen.add((cand_v1, cand_v2))
        score = _compute_preprocessed(cand_v1, cand_v2, options)
        if score < best:
            best = score
            if best == 0:
                return best
    return best


def _getChar(v: str, i: int) -> str | None:
    if i < 0 or i >= len(v):
        return None
    return v[i]


def _simple(v1: str, v2: str, options: Options) -> float:
    best_score = None
    for i in range(1 - len(v2), len(v1), 1):
        this_score = 0
        for j in range(len(v2)):
            c1 = _getChar(v1, i + j)
            c2 = _getChar(v2, j)
            this_score += options.characterDistance(c1, c2)
        if best_score is None or this_score < best_score:
            best_score = this_score
        if best_score == 0:
            return best_score
    return best_score


def _getWordIndexes(v: str) -> list[int]:
    indexes = []
    for i, c in enumerate(v):
        if i == 0:
            indexes.append(i)
        elif v[i - 1].isspace() and not c.isspace():
            indexes.append(i)
    return indexes


def _word(v1: str, v2: str, options: Options) -> float:
    best_score = None
    v1_inds = _getWordIndexes(v1)
    v2_inds = _getWordIndexes(v2)
    for i in v1_inds:
        for v2_align in v2_inds:
            this_score = 0
            # Compare with aligning v1[i] with v2[v2_align]
            for j in range(len(v2)):
                c1 = _getChar(v1, i + j - v2_align)
                c2 = _getChar(v2, j)
                this_score += options.characterDistance(c1, c2)
            if best_score is None or this_score < best_score:
                best_score = this_score
            if best_score == 0:
                return best_score
    return best_score
