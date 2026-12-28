import enum, orjson
class Size(enum.StrEnum):
    BIG = 'big'
class Word(str):
    def __str__(self):
        return 'another'
print(orjson.dumps({Word('k'): 1, Size.BIG: 2}, option=orjson.OPT_NON_STR_KEYS))
for v in ({Word('k'): 1}, {Size.BIG: 1}):
    try:
        print(orjson.dumps(v))
    except TypeError as e:
        print('TypeError', e)
