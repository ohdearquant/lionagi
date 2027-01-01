# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""`extract_docstring`: what a docstring says of a function and of each of its parameters."""

import pytest

from lionagi.libs.schema.extract_docstring import extract_docstring


def read(doc, *style):
    def function():
        pass

    function.__doc__ = doc
    return extract_docstring(function, *style)


@pytest.mark.parametrize("style", ["google", "rest", " Google ", "reST"])
@pytest.mark.parametrize(
    ("doc", "description"),
    [
        (None, None),
        (" \n ", None),
        ("Looks it up.", "Looks it up."),
        ("\n    Looks it up.\n    ", "Looks it up."),
        (
            "Finds a book by its title,\n    author or year.\n\n    Slow.",
            "Finds a book by its title, author or year.",
        ),
        ("Looks.\n    Returns:\n        text", "Looks."),
        ("Looks.\n    :returns: text", "Looks."),
        ("Args:\n        x: one", None),
        (":param x: one: two", None),
        (":class:`Book` by title: one.\n    :returns: `Book`", ":class:`Book` by title: one."),
        ("Gives a\n    :py:class:`Book`.\n    :rtype: Book", "Gives a :py:class:`Book`."),
    ],
)
def test_the_description_is_the_first_paragraph_as_one_line(doc, description, style):
    assert read(doc, style)[0] == description


@pytest.mark.parametrize("header", ["Args:", "Arguments:", "Params:", "parameters:", "Args"])
def test_the_parameters_of_a_google_docstring(header):
    doc = f"""Measures.

    Arguments are not changed.

    {header}
        data (list[dict[str, int]], optional): what to measure
        how (str): the method: a name.
            Supported methods: 'mean', 'median'.

            The first is the default.
        x, y: where
          it is
        *rest: the others
        **more:
            any option
        bare

    Returns:
        dict: not a parameter
    """
    assert read(doc) == (
        "Measures.",
        {
            "data": "what to measure",
            "how": "the method: a name. Supported methods: 'mean', 'median'. The first is the default.",
            "x": "where it is",
            "y": "where it is",
            "rest": "the others",
            "more": "any option bare",
        },
    )


def test_the_parameters_of_a_rest_docstring():
    doc = """Measures.

    :param data: what to measure
    :type data: list
    :param str how: the method: a name,
        such as mean

        or median
    :param dict[str, int] x:
        where it is
    :returns: the sum,
        computed exactly
    :param *rest: the others
    And more.
        :param
    :param nothing
    """
    assert read(doc, "rest")[1] == {
        "data": "what to measure",
        "how": "the method: a name, such as mean or median",
        "x": "where it is",
        "rest": "the others",
    }


@pytest.mark.parametrize(
    "doc", ["Looks.", "Looks.\n\n    Args:\n        nothing to say here\n", "Looks.\n\n    Args:"]
)
def test_a_docstring_that_names_no_parameter_says_nothing_of_one(doc):
    assert read(doc) == read(doc, "rest") == ("Looks.", {})


def test_another_style_is_refused():
    with pytest.raises(ValueError, match="numpy is not supported"):
        read("Looks.", "numpy")
