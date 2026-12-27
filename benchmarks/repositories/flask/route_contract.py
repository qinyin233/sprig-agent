"""Additional local assertions for the route table. Never copied into the candidate."""

import pytest
from click.testing import CliRunner
from flask import Flask
from flask.cli import FlaskGroup


def routes(app, *args):
    group = FlaskGroup(create_app=lambda: app)
    result = CliRunner().invoke(group, ["routes", *args])
    assert result.exit_code == 0
    return result.output.splitlines()


@pytest.mark.parametrize("by_host", [True, False])
def test_domain_sort_and_column_values(by_host):
    app = Flask(__name__, static_folder=None, host_matching=by_host)
    key = "host" if by_host else "subdomain"
    for endpoint, domain in (("first", "zed"), ("second", "alpha")):
        app.add_url_rule(f"/{endpoint}", endpoint=endpoint, **{key: domain})
    header, _, a, b = routes(app, "--sort", "domain")
    assert key.title() in header.split()
    assert {"second", "alpha", "/second"} <= set(a.split())
    assert {"first", "zed", "/first"} <= set(b.split())


def test_no_extra_column_for_plain_routes():
    app = Flask(__name__, static_folder=None)
    app.add_url_rule("/plain", endpoint="plain")
    header = routes(app)[0].split()
    assert "Host" not in header and "Subdomain" not in header
