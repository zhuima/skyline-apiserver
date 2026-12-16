# SPDX-License-Identifier: Apache-2.0
"""A deployment without working Neutron can still list its Ironic endpoint."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from skyline_apiserver.client.openstack import system


@pytest.fixture
def catalog():
    session = Mock()
    services = {"baremetal": [{"id": "sample"}]}
    config = SimpleNamespace(
        interface_type="public",
        service_mapping={"baremetal": "ironic", "network": "neutron"},
        nginx_prefix="api/openstack",
        extension_mapping={"router": "router"},
    )
    with (
        patch.object(system, "get_system_session", return_value=session) as factory,
        patch.object(system, "CONF", openstack=config),
        patch.object(system, "utils") as utils,
    ):
        utils.get_access.return_value.service_catalog.get_endpoints.return_value = services
        utils.get_endpoint.return_value = "https://network.example.org"
        yield services, session, factory, utils


def test_no_neutron(catalog):
    _, session, _, utils = catalog
    assert system.get_endpoints("RegionOne") == {"ironic": "/api/openstack/regionone/ironic"}
    utils.get_endpoint.assert_not_called()
    session.get.assert_not_called()


@pytest.mark.parametrize("suffix", ["", "/", "/v2.0/"])
def test_neutron_extensions_reuse_the_scoped_session(catalog, suffix):
    services, session, factory, utils = catalog
    services["network"] = [{"id": "test"}]
    utils.get_endpoint.return_value += suffix
    session.get.return_value.json.return_value = {"extensions": [{"alias": "router"}]}
    endpoints = system.get_endpoints("RegionOne", original_ip="192.0.2.1")
    factory.assert_called_once_with(original_ip="192.0.2.1")
    utils.get_endpoint.assert_called_once_with(
        region="RegionOne", service="network", session=session
    )
    session.get.assert_called_once_with(
        "https://network.example.org/v2.0/extensions", timeout=(1, 3), connect_retries=0
    )
    assert endpoints["router"] == endpoints["neutron"]


@pytest.mark.parametrize("failure", [TimeoutError, ValueError, KeyError])
def test_network_outage_only_removes_network(catalog, failure):
    services, session, _, _ = catalog
    services["network"] = [{"id": "test"}]
    session.get.side_effect = failure("private server detail")
    with patch.object(system, "LOG") as log:
        assert system.get_endpoints("RegionOne") == {"ironic": "/api/openstack/regionone/ironic"}
        assert "private server detail" not in str(log.warning.call_args)
