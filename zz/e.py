import sys
sys.path.insert(0, 'zz')
from put import put
put('tests/libs/test_json_text.py', [
    ('class Word(str):\n', 'class Size(enum.StrEnum):\n    BIG = "big"\n\n\nclass Word(str):\n'),
    ('    ({10: 1, 9: 2, "a": 3}, ("allow_non_str_keys", "sort_keys"), \'{"10":1,"9":2,"a":3}\'),\n',
     '    ({10: 1, 9: 2, "a": 3}, ("allow_non_str_keys", "sort_keys"), \'{"10":1,"9":2,"a":3}\'),\n    ({Word("k"): 1, Size.BIG: 2}, ("allow_non_str_keys",), \'{"k":1,"big":2}\'),\n'),
    ('        ({1: 2}, "Dict key must be str"),\n',
     '        ({1: 2}, "Dict key must be str"),\n        ({Word("k"): 1}, "Dict key must be str"),\n        ({Size.BIG: 1}, "Dict key must be str"),\n'),
])
put('lionagi/ln/_json_dump.py', [
    ('    """Serialize to UTF-8 bytes; safe_fallback=True for logging only.\n\n',
     '    """Serialize to UTF-8 bytes; safe_fallback=True for logging only.\n\n    A dict key whose type is not exactly `str`, a member of a `StrEnum` included, raises TypeError\n    unless allow_non_str_keys=True.\n\n'),
])
