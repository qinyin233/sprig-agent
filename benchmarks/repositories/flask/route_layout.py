"""External v2 checks of visible rows. Never read the candidate implementation."""
import pytest
from click.testing import CliRunner
from flask import Flask
from flask.cli import FlaskGroup


def output(app, *args):
    result = CliRunner().invoke(FlaskGroup(create_app=lambda: app), ["routes", *args])
    assert result.exit_code == 0
    return result.output.splitlines()


def assert_table(lines, rows, *, plain=False):
    header, divider, *values = lines
    fields = header.split()
    assert fields and len(fields) == len(set(fields))
    assert all(set(row) == set(fields) for row in rows)
    if plain:
        assert fields == ["Endpoint", "Methods", "Rule"]
    # Field order for new columns is intentionally unspecified. All data and
    # the separator must align with the chosen headings, even for empty cells.
    widths = {name: max(len(name), *(len(row[name]) for row in rows)) for name in fields}

    def render(row):
        return "  ".join(row[name].ljust(widths[name]) for name in fields).rstrip()

    # Some versions pad the final cell and some omit trailing spaces.
    assert all(len(line) <= len(divider) for line in lines)
    assert header.rstrip(" ") == render({name: name for name in fields})
    assert divider == "  ".join("-" * widths[name] for name in fields)
    assert [line.rstrip(" ") for line in values] == [render(row) for row in rows]


@pytest.mark.parametrize("all_methods", [False, True])
def test_plain_table_alignment(all_methods):
    app = Flask(__name__, static_folder=None)
    app.add_url_rule("/z", endpoint="z")
    app.add_url_rule("/a/fairly/long/path", endpoint="alpha_endpoint", methods=["POST"])
    rows = [
        {"Endpoint": "alpha_endpoint", "Rule": "/a/fairly/long/path",
         "Methods": "OPTIONS, POST" if all_methods else "POST"},
        {"Endpoint": "z", "Rule": "/z", "Methods": "GET, HEAD, OPTIONS" if all_methods else "GET"},
    ]
    args = ["--all-methods"] if all_methods else []
    assert_table(output(app, *args), rows, plain=True)


@pytest.mark.parametrize("key", ["host", "subdomain"])
def test_domain_table_alignment(key):
    app = Flask(__name__, static_folder=None, host_matching=key == "host")
    app.add_url_rule("/aa", endpoint="first", **{key: "team-alphabet"})
    app.add_url_rule("/zzzzzzzzzzzz", endpoint="second", **{key: "docs"})
    rows = [
        {"Endpoint": "second", "Methods": "GET", "Rule": "/zzzzzzzzzzzz", key.title(): "docs"},
        {"Endpoint": "first", "Methods": "GET", "Rule": "/aa", key.title(): "team-alphabet"},
    ]
    assert_table(output(app, "--sort", "domain"), rows)


def test_default_subdomain_is_an_empty_cell_with_rule_sort():
    app = Flask(__name__, static_folder=None)
    app.add_url_rule("/z", endpoint="a")
    app.add_url_rule("/b", endpoint="b", subdomain="widgets")
    rows = [
        {"Endpoint": "b", "Methods": "GET", "Rule": "/b", "Subdomain": "widgets"},
        {"Endpoint": "a", "Methods": "GET", "Rule": "/z", "Subdomain": ""},
    ]
    assert_table(output(app, "--sort", "rule"), rows)
