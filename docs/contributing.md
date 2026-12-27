# Contributing

Read [`CONTRIBUTING.md`](https://github.com/ohdearquant/lionagi/blob/main/CONTRIBUTING.md) for pull requests, and
[`AGENT.md`](https://github.com/ohdearquant/lionagi/blob/main/AGENT.md) for commands, coding standards and tests.

A fix to 1.x, `lionhub`, Lion Studio or the `li` command is a pull request into the `release/1.x` branch.

## Documentation

```bash
uv run pytest -n0 tests/docs    # runs every Python example of these pages
uv run mkdocs build --strict    # finds broken links
uv run mkdocs serve             # shows the site as you write
```

An example that asks a model names the answers in a comment on the line above it, and the test gives them:

````markdown
<!-- the model answers: ["Four."] -->
```python
print(await branch.chat("Two and two?"))
```
````

Next: [architecture decisions](adr/README.md) and the [code of conduct](code-of-conduct.md).
