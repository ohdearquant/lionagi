import pathlib, os
p = pathlib.Path(os.environ['TMPDIR'], 'w/lionagi/ln/_json_dump.py')
s = p.read_text()
old = 'name = key if type(key) is str else self._key(key)'
assert s.count(old) == 1
p.write_text(s.replace(old, 'name = str.__str__(key) if isinstance(key, str) else self._key(key)'))
