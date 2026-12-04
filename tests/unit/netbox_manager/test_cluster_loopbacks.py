# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the cluster loopback pipeline (issue #253, groups 2-5).

Covers, in order:

* ``_get_cluster_segment_config_context`` -- segment-context lookup by name
  (group 2), driven through the fake ``pynetbox.api`` passed as its
  ``netbox_api`` parameter.
* ``group_devices_by_cluster`` -- pure bucketing by ``device.cluster.id``
  (group 3).
* ``_bay_name_offset``, ``_get_device_type_bay_offsets`` and
  ``_resolve_loopback_placement`` -- which device's rack position a loopback
  address is computed from, and the per-device offset added to it, for
  rack-mounted devices and devices installed in a device bay (issue #296).
* ``calculate_loopback_ips`` -- pure IPv4/IPv6 loopback arithmetic with exact
  address strings (group 4), from the device's own rack position or the one of
  its chassis.
* ``_generate_cluster_loopback_tasks`` -- the end-to-end generator wired to the
  fake API via ``create_netbox_api`` (group 5).

The loopback-gate and role helpers are covered in ``test_loopback_gate.py`` and
``test_helpers.py`` (Tier 1, #247); only their effect inside the generator is
asserted here.
"""

import ipaddress
from types import SimpleNamespace

import pytest

from netbox_manager import main

IPV4_NETWORK = ipaddress.IPv4Network("10.10.128.0/24")
IPV6_NETWORK = ipaddress.IPv6Network("fd93:363d:dab8::/64")


def _parent(device_id, name, bay_name):
    """Build the ``parent_device`` NetBox returns for a device in a bay."""
    return SimpleNamespace(
        id=device_id, name=name, device_bay=SimpleNamespace(name=bay_name)
    )


def _logged(caplog, level, *needles):
    """Return whether one record at ``level`` contains every needle."""
    return any(
        record.levelname == level
        and all(needle in record.getMessage() for needle in needles)
        for record in caplog.records
    )


class TestGetClusterSegmentConfigContext:
    """``_get_cluster_segment_config_context`` selects the context by name."""

    def test_name_match_returns_data_verbatim(
        self, make_netbox_api, make_config_context
    ):
        # Data carries _segment_loopback_network_ipv4, so the debug branch runs;
        # the returned object is the context's own data dict, unchanged.
        data = {
            "_segment_loopback_network_ipv4": "10.10.128.0/24",
            "_segment_loopback_network_ipv6": "fd93:363d:dab8::/64",
            "extra": 1,
        }
        ctx = make_config_context(name="seg-a", data=data)
        fake_api = make_netbox_api(config_contexts_by_cluster={7: [ctx]})

        result = main._get_cluster_segment_config_context(fake_api, 7, "seg-a")

        assert result is data

    def test_name_match_without_loopback_key_still_returns_data(
        self, make_netbox_api, make_config_context
    ):
        # The debug branch is skipped (no _segment_loopback_network_ipv4) but the
        # data dict is still returned verbatim.
        data = {"some_other_key": "value"}
        ctx = make_config_context(name="seg-a", data=data)
        fake_api = make_netbox_api(config_contexts_by_cluster={7: [ctx]})

        assert main._get_cluster_segment_config_context(fake_api, 7, "seg-a") is data

    @pytest.mark.parametrize("falsy_data", [None, {}])
    def test_name_match_with_falsy_data_returns_empty(
        self, make_netbox_api, make_config_context, falsy_data
    ):
        ctx = make_config_context(name="seg-a", data=falsy_data)
        fake_api = make_netbox_api(config_contexts_by_cluster={7: [ctx]})

        assert main._get_cluster_segment_config_context(fake_api, 7, "seg-a") == {}

    def test_no_name_match_returns_empty_and_filters_by_cluster_id(
        self, make_netbox_api, make_config_context
    ):
        # A differently-named context in first position proves selection is by
        # name, not by filter position.
        ctx = make_config_context(name="other-segment", data={"x": 1})
        fake_api = make_netbox_api(config_contexts_by_cluster={7: [ctx]})

        assert main._get_cluster_segment_config_context(fake_api, 7, "seg-a") == {}
        assert fake_api.extras.config_contexts.filter_calls == [{"clusters": 7}]

    def test_lookup_exception_returns_empty(self, make_netbox_api):
        fake_api = make_netbox_api(config_contexts_error=RuntimeError("boom"))

        assert main._get_cluster_segment_config_context(fake_api, 7, "seg-a") == {}


class TestGroupDevicesByCluster:
    """``group_devices_by_cluster`` buckets devices by ``cluster.id``."""

    def test_same_cluster_accumulates_in_order(self, make_device, make_cluster):
        # Two cluster objects sharing an id but distinct identities: the bucket
        # must keep the first-seen object.
        first = make_cluster(cluster_id=1, name="seg-a")
        second = make_cluster(cluster_id=1, name="seg-a-dup")
        d0 = make_device(name="d0", cluster=first)
        d1 = make_device(name="d1", cluster=second)

        result = main.group_devices_by_cluster([d0, d1])

        assert set(result) == {1}
        assert result[1]["devices"] == [d0, d1]
        assert result[1]["cluster"] is first

    def test_distinct_clusters_produce_distinct_buckets(
        self, make_device, make_cluster
    ):
        c1 = make_cluster(cluster_id=1)
        c2 = make_cluster(cluster_id=2)
        d0 = make_device(name="d0", cluster=c1)
        d1 = make_device(name="d1", cluster=c2)

        result = main.group_devices_by_cluster([d0, d1])

        assert set(result) == {1, 2}
        assert result[1]["devices"] == [d0]
        assert result[2]["devices"] == [d1]
        assert result[1]["cluster"] is c1
        assert result[2]["cluster"] is c2

    def test_empty_input_returns_empty_dict(self):
        assert main.group_devices_by_cluster([]) == {}


class TestBayNameOffset:
    """``_bay_name_offset`` maps a bay name ending in N to the offset N - 1."""

    @pytest.mark.parametrize(
        "bay_name, expected",
        [("node-1", 0), ("node-2", 1), ("Bay 04", 3), ("12", 11)],
    )
    def test_trailing_number_minus_one(self, bay_name, expected):
        assert main._bay_name_offset(bay_name) == expected

    def test_empty_string_returns_none(self):
        assert main._bay_name_offset("") is None

    def test_none_returns_none(self):
        assert main._bay_name_offset(None) is None

    @pytest.mark.parametrize("bay_name", ["node-a", "node-1a"])
    def test_no_trailing_digits_returns_none(self, bay_name):
        assert main._bay_name_offset(bay_name) is None

    def test_trailing_zero_returns_none(self):
        # node-0 would give -1; a negative offset is never derived.
        assert main._bay_name_offset("node-0") is None


class TestGetDeviceTypeBayOffsets:
    """``_get_device_type_bay_offsets`` fetches a device type's mapping once."""

    def test_returns_mapping_of_fetched_device_type(self, make_netbox_api):
        mapping = {"node-1": 0, "node-2": 2}
        fake_api = make_netbox_api(
            device_types_by_id={
                5: SimpleNamespace(custom_fields={"loopback_bay_offsets": mapping})
            }
        )

        assert main._get_device_type_bay_offsets(fake_api, 5, {}) == mapping
        assert fake_api.dcim.device_types.get_calls == [5]

    def test_empty_custom_fields_returns_none(self, make_netbox_api):
        fake_api = make_netbox_api(
            device_types_by_id={5: SimpleNamespace(custom_fields={})}
        )

        assert main._get_device_type_bay_offsets(fake_api, 5, {}) is None

    def test_unknown_device_type_returns_sentinel_and_logs_error(
        self, make_netbox_api, caplog
    ):
        # dcim.device_types.get returns None for an id NetBox does not know
        # (pynetbox turns the 404 into None). The id comes from the chassis
        # record, so this is a failed lookup, not an empty mapping.
        fake_api = make_netbox_api()
        cache = {}

        result = main._get_device_type_bay_offsets(fake_api, 5, cache)

        assert result is main._BAY_OFFSETS_LOOKUP_FAILED
        assert cache[5] is main._BAY_OFFSETS_LOOKUP_FAILED
        assert fake_api.dcim.device_types.get_calls == [5]
        assert _logged(caplog, "ERROR", "device type id 5", "no device type")

    def test_request_error_returns_sentinel_and_logs_error(
        self, make_netbox_api, make_request_error, caplog
    ):
        fake_api = make_netbox_api(device_types_error=make_request_error())

        result = main._get_device_type_bay_offsets(fake_api, 5, {})

        assert result is main._BAY_OFFSETS_LOOKUP_FAILED
        assert _logged(caplog, "ERROR", "device type id 5")

    def test_mapping_is_cached(self, make_netbox_api):
        mapping = {"node-2": 2}
        fake_api = make_netbox_api(
            device_types_by_id={
                5: SimpleNamespace(custom_fields={"loopback_bay_offsets": mapping})
            }
        )
        cache = {}

        assert main._get_device_type_bay_offsets(fake_api, 5, cache) == mapping
        assert main._get_device_type_bay_offsets(fake_api, 5, cache) == mapping
        assert fake_api.dcim.device_types.get_calls == [5]

    def test_failed_lookup_is_cached(self, make_netbox_api, make_request_error):
        fake_api = make_netbox_api(device_types_error=make_request_error())
        cache = {}

        main._get_device_type_bay_offsets(fake_api, 5, cache)
        second = main._get_device_type_bay_offsets(fake_api, 5, cache)

        assert second is main._BAY_OFFSETS_LOOKUP_FAILED
        assert fake_api.dcim.device_types.get_calls == [5]


class TestResolveLoopbackPlacement:
    """``_resolve_loopback_placement`` picks the position source and offset.

    The bay cases install ``mgr3017`` (id 1) in a bay of the chassis
    ``hou3017`` (id 100, rack position 17), whose device type has id 10.
    """

    @staticmethod
    def _chassis(make_device, *, device_type_id=10):
        return make_device(
            name="hou3017", device_id=100, position=17, device_type_id=device_type_id
        )

    @staticmethod
    def _bay_device(make_device, bay_name, custom_fields=None):
        return make_device(
            name="mgr3017",
            device_id=1,
            custom_fields=custom_fields,
            parent_device=_parent(100, "hou3017", bay_name),
        )

    @staticmethod
    def _api(make_netbox_api, mapping=None, **kwargs):
        custom_fields = {} if mapping is None else {"loopback_bay_offsets": mapping}
        return make_netbox_api(
            device_types_by_id={10: SimpleNamespace(custom_fields=custom_fields)},
            **kwargs,
        )

    def test_rack_mounted_device_without_custom_field(
        self, make_device, make_netbox_api
    ):
        device = make_device(name="node-3", device_id=1, position=3)
        fake_api = make_netbox_api()

        rack_device, offset = main._resolve_loopback_placement(
            fake_api, device, {1: device}, {}
        )

        assert rack_device is device
        assert offset == 0
        assert fake_api.dcim.device_types.get_calls == []

    def test_device_without_custom_fields_and_parent_device_attributes(
        self, make_netbox_api
    ):
        device = SimpleNamespace(name="node-3", position=3)

        rack_device, offset = main._resolve_loopback_placement(
            make_netbox_api(), device, {}, {}
        )

        assert rack_device is device
        assert offset == 0

    @pytest.mark.parametrize("raw, expected", [(3, 3), (0, 0), ("-1", -1)])
    def test_rack_mounted_device_with_custom_field(
        self, make_device, make_netbox_api, raw, expected
    ):
        device = make_device(
            name="node-3", position=3, custom_fields={"loopback_device_offset": raw}
        )

        rack_device, offset = main._resolve_loopback_placement(
            make_netbox_api(), device, {}, {}
        )

        assert rack_device is device
        assert offset == expected

    def test_invalid_custom_field_skips_device(
        self, make_device, make_netbox_api, caplog
    ):
        device = make_device(
            name="node-3", position=3, custom_fields={"loopback_device_offset": "abc"}
        )

        assert (
            main._resolve_loopback_placement(make_netbox_api(), device, {}, {}) is None
        )
        assert _logged(caplog, "WARNING", "node-3", "loopback_device_offset")

    @pytest.mark.parametrize("bay_name, expected", [("node-1", 0), ("node-2", 1)])
    def test_bay_name_rule_without_mapping(
        self, make_device, make_netbox_api, bay_name, expected
    ):
        chassis = self._chassis(make_device)
        device = self._bay_device(make_device, bay_name)

        rack_device, offset = main._resolve_loopback_placement(
            self._api(make_netbox_api), device, {100: chassis}, {}
        )

        assert rack_device is chassis
        assert offset == expected

    @pytest.mark.parametrize(
        "mapping, bay_name, expected",
        [
            ({"node-2": 4}, "node-2", 4),
            # The mapping has no entry for node-1, so the bay name rule applies.
            ({"node-2": 4}, "node-1", 0),
            # A string entry is converted, and covers a bay name without a number.
            ({"sled-a": "5"}, "sled-a", 5),
        ],
    )
    def test_device_type_mapping(
        self, make_device, make_netbox_api, mapping, bay_name, expected
    ):
        chassis = self._chassis(make_device)
        device = self._bay_device(make_device, bay_name)

        rack_device, offset = main._resolve_loopback_placement(
            self._api(make_netbox_api, mapping), device, {100: chassis}, {}
        )

        assert rack_device is chassis
        assert offset == expected

    # 0 is a set value, not an unset one: it must win over the mapping too.
    @pytest.mark.parametrize("explicit", [7, 0])
    def test_device_custom_field_wins_over_mapping(
        self, make_device, make_netbox_api, explicit
    ):
        chassis = self._chassis(make_device)
        device = self._bay_device(
            make_device, "node-2", custom_fields={"loopback_device_offset": explicit}
        )
        fake_api = self._api(make_netbox_api, {"node-2": 4})

        rack_device, offset = main._resolve_loopback_placement(
            fake_api, device, {100: chassis}, {}
        )

        assert rack_device is chassis
        assert offset == explicit
        assert fake_api.dcim.device_types.get_calls == []

    def test_chassis_without_device_type_uses_bay_name(
        self, make_device, make_netbox_api
    ):
        chassis = self._chassis(make_device, device_type_id=None)
        device = self._bay_device(make_device, "node-2")
        fake_api = self._api(make_netbox_api)

        rack_device, offset = main._resolve_loopback_placement(
            fake_api, device, {100: chassis}, {}
        )

        assert rack_device is chassis
        assert offset == 1
        assert fake_api.dcim.device_types.get_calls == []

    def test_chassis_missing_from_devices_skips_device(
        self, make_device, make_netbox_api, caplog
    ):
        device = self._bay_device(make_device, "node-1")

        assert (
            main._resolve_loopback_placement(self._api(make_netbox_api), device, {}, {})
            is None
        )
        assert _logged(caplog, "WARNING", "mgr3017", "did not return")

    def test_failed_device_type_lookup_skips_device(
        self, make_device, make_netbox_api, make_request_error, caplog
    ):
        chassis = self._chassis(make_device)
        device = self._bay_device(make_device, "node-1")
        fake_api = self._api(make_netbox_api, device_types_error=make_request_error())

        assert (
            main._resolve_loopback_placement(fake_api, device, {100: chassis}, {})
            is None
        )
        assert _logged(caplog, "WARNING", "mgr3017", "could not be read")

    def test_unknown_device_type_skips_device(
        self, make_device, make_netbox_api, caplog
    ):
        # NetBox returns no device type for the chassis's id. The bay name
        # would give offset 0; the device is skipped instead.
        chassis = self._chassis(make_device)
        device = self._bay_device(make_device, "node-1")
        fake_api = make_netbox_api()

        assert (
            main._resolve_loopback_placement(fake_api, device, {100: chassis}, {})
            is None
        )
        assert _logged(caplog, "WARNING", "mgr3017", "could not be read")

    def test_mapping_that_is_not_an_object_skips_device(
        self, make_device, make_netbox_api, caplog
    ):
        chassis = self._chassis(make_device)
        device = self._bay_device(make_device, "node-1")

        assert (
            main._resolve_loopback_placement(
                self._api(make_netbox_api, [1, 2]), device, {100: chassis}, {}
            )
            is None
        )
        assert _logged(caplog, "WARNING", "invalid loopback_bay_offsets")

    def test_mapping_entry_not_convertible_skips_device(
        self, make_device, make_netbox_api, caplog
    ):
        chassis = self._chassis(make_device)
        device = self._bay_device(make_device, "node-1")

        assert (
            main._resolve_loopback_placement(
                self._api(make_netbox_api, {"node-1": "x"}),
                device,
                {100: chassis},
                {},
            )
            is None
        )
        assert _logged(caplog, "WARNING", "invalid loopback_bay_offsets entry")

    @pytest.mark.parametrize(
        "parent_device",
        [
            _parent(100, "hou3017", "sled-a"),
            SimpleNamespace(id=100, name="hou3017", device_bay=None),
        ],
        ids=["bay-name-without-number", "no-device-bay"],
    )
    def test_no_derivable_offset_skips_device(
        self, make_device, make_netbox_api, caplog, parent_device
    ):
        chassis = self._chassis(make_device)
        device = make_device(name="mgr3017", device_id=1, parent_device=parent_device)

        assert (
            main._resolve_loopback_placement(
                self._api(make_netbox_api), device, {100: chassis}, {}
            )
            is None
        )
        assert _logged(caplog, "WARNING", "no loopback offset can be derived")

    @pytest.mark.parametrize(
        "mapping, custom_fields, expected",
        [
            (None, None, "loopback offset 1 (bay name)"),
            ({"node-2": 4}, None, "loopback offset 4 (device type mapping)"),
            (
                {"node-2": 4},
                {"loopback_device_offset": 7},
                "loopback offset 7 (device custom field)",
            ),
        ],
    )
    def test_successful_bay_resolution_logs_its_source(
        self, make_device, make_netbox_api, caplog, mapping, custom_fields, expected
    ):
        caplog.set_level("DEBUG")
        chassis = self._chassis(make_device)
        device = self._bay_device(make_device, "node-2", custom_fields=custom_fields)

        main._resolve_loopback_placement(
            self._api(make_netbox_api, mapping), device, {100: chassis}, {}
        )

        assert _logged(
            caplog,
            "DEBUG",
            "Device 'mgr3017' in bay 'node-2' of 'hou3017': " + expected,
        )


class TestCalculateLoopbackIps:
    """``calculate_loopback_ips`` maps a rack position to loopback addresses."""

    def test_position_none_returns_none_pair(self, make_device):
        device = make_device(name="d0", position=None)
        assert main.calculate_loopback_ips(device, IPV4_NETWORK, None, 0) == (
            None,
            None,
        )

    def test_string_position_is_coerced(self, make_device):
        # "10" -> int 10; byte_4 = 10 * 2 - 1 + 0 = 19.
        device = make_device(name="d0", position="10")
        assert main.calculate_loopback_ips(device, IPV4_NETWORK, None, 0) == (
            "10.10.128.19/32",
            None,
        )

    def test_non_convertible_position_returns_none_pair(self, make_device):
        device = make_device(name="d0", position="abc")
        assert main.calculate_loopback_ips(device, IPV4_NETWORK, None, 0) == (
            None,
            None,
        )

    def test_default_multiplicator_ipv4_only(self, make_device):
        # byte_4 = 3 * 2 - 1 + 0 = 5.
        device = make_device(name="d0", position=3)
        assert main.calculate_loopback_ips(device, IPV4_NETWORK, None, 0) == (
            "10.10.128.5/32",
            None,
        )

    def test_non_default_multiplicator_and_offset(self, make_device):
        # byte_4 = 3 * 4 - 1 + 10 = 21.
        device = make_device(name="d0", position=3)
        assert main.calculate_loopback_ips(
            device, IPV4_NETWORK, None, 10, multiplicator=4
        ) == ("10.10.128.21/32", None)

    def test_ipv6_suffix_mapping(self, make_device):
        # The four IPv4 octets (10.10.128.5) become the a:b:c:d suffix appended
        # to the ::-stripped network prefix.
        device = make_device(name="d0", position=3)
        assert main.calculate_loopback_ips(device, IPV4_NETWORK, IPV6_NETWORK, 0) == (
            "10.10.128.5/32",
            "fd93:363d:dab8:0:10:10:128:5/128",
        )

    def test_ipv4_arithmetic_error_returns_none_pair(self, make_device):
        # A network object without ``network_address`` makes the IPv4 arithmetic
        # raise; the outer except returns (None, None).
        device = make_device(name="d0", position=3)
        assert main.calculate_loopback_ips(device, None, IPV6_NETWORK, 0) == (
            None,
            None,
        )

    def test_ipv6_mapping_error_keeps_ipv4(self, make_device):
        # A truthy IPv6 stand-in without ``network_address`` makes only the inner
        # IPv6 mapping raise; the IPv4 result survives.
        device = make_device(name="d0", position=3)
        assert main.calculate_loopback_ips(
            device, IPV4_NETWORK, SimpleNamespace(), 0
        ) == ("10.10.128.5/32", None)

    def test_rack_device_position_is_used(self, make_device):
        # The device in a bay has no position; its chassis at 17 gives
        # byte_4 = 17 * 2 - 1 + 0 = 33.
        device = make_device(name="mgr3017", position=None)
        chassis = make_device(name="hou3017", position=17)
        assert main.calculate_loopback_ips(
            device, IPV4_NETWORK, None, 0, rack_device=chassis
        ) == ("10.10.128.33/32", None)

    def test_rack_device_with_offset_and_ipv6(self, make_device):
        # byte_4 = 17 * 2 - 1 + 1 = 34.
        device = make_device(name="mgr3017", position=None)
        chassis = make_device(name="hou3017", position=17)
        assert main.calculate_loopback_ips(
            device, IPV4_NETWORK, IPV6_NETWORK, 1, rack_device=chassis
        ) == ("10.10.128.34/32", "fd93:363d:dab8:0:10:10:128:34/128")

    def test_rack_device_without_position_returns_none_pair(self, make_device, caplog):
        device = make_device(name="mgr3017", position=None)
        chassis = make_device(name="hou3017", position=None)
        assert main.calculate_loopback_ips(
            device, IPV4_NETWORK, None, 0, rack_device=chassis
        ) == (None, None)
        assert _logged(caplog, "WARNING", "mgr3017", "hou3017", "no rack position")

    def test_rack_device_non_convertible_position_returns_none_pair(self, make_device):
        device = make_device(name="mgr3017", position=None)
        chassis = make_device(name="hou3017", position="abc")
        assert main.calculate_loopback_ips(
            device, IPV4_NETWORK, None, 0, rack_device=chassis
        ) == (None, None)


@pytest.fixture
def roles(monkeypatch):
    """Pin NODE_ROLES / SWITCH_ROLES so loopback eligibility is unambiguous."""
    monkeypatch.setitem(main.settings, "NODE_ROLES", ["control"])
    monkeypatch.setitem(main.settings, "SWITCH_ROLES", ["leaf"])


def _wire(
    monkeypatch,
    make_netbox_api,
    *,
    devices,
    config_contexts_by_cluster=None,
    device_types_by_id=None,
    device_types_error=None,
):
    """Point ``main.create_netbox_api`` at a fake API for the cluster generator."""
    fake_api = make_netbox_api(
        devices=devices,
        config_contexts_by_cluster=config_contexts_by_cluster,
        device_types_by_id=device_types_by_id,
        device_types_error=device_types_error,
    )
    monkeypatch.setattr(main, "create_netbox_api", lambda: fake_api)
    return fake_api


def _ip_task(address, device):
    return {
        "ip_address": {
            "address": address,
            "assigned_object": {"name": "Loopback0", "device": device},
        }
    }


class TestGenerateClusterLoopbackTasks:
    """``_generate_cluster_loopback_tasks`` emits per-device loopback IPs."""

    def test_happy_path_ipv4_and_ipv6_in_device_order(
        self, roles, monkeypatch, make_netbox_api, make_device, make_cluster
    ):
        cluster = make_cluster(cluster_id=1, name="seg-a")
        devices = [
            make_device(
                name="node-3", role_slug="control", cluster=cluster, position=3
            ),
            make_device(
                name="node-4", role_slug="control", cluster=cluster, position=4
            ),
            # A cluster-less device must be filtered out before grouping.
            make_device(
                name="no-cluster", role_slug="control", cluster=None, position=9
            ),
        ]
        ctx = SimpleNamespace(
            name="seg-a",
            data={
                "_segment_loopback_network_ipv4": "10.10.128.0/24",
                "_segment_loopback_network_ipv6": "fd93:363d:dab8::/64",
            },
        )
        _wire(
            monkeypatch,
            make_netbox_api,
            devices=devices,
            config_contexts_by_cluster={1: [ctx]},
        )

        result = main._generate_cluster_loopback_tasks()

        assert result == {
            "ip_address": [
                _ip_task("10.10.128.5/32", "node-3"),
                _ip_task("fd93:363d:dab8:0:10:10:128:5/128", "node-3"),
                _ip_task("10.10.128.7/32", "node-4"),
                _ip_task("fd93:363d:dab8:0:10:10:128:7/128", "node-4"),
            ]
        }

    def test_empty_config_context_skips_cluster(
        self, roles, monkeypatch, make_netbox_api, make_device, make_cluster
    ):
        cluster = make_cluster(cluster_id=1, name="seg-a")
        devices = [
            make_device(name="node-3", role_slug="control", cluster=cluster, position=3)
        ]
        ctx = SimpleNamespace(name="seg-a", data={})
        _wire(
            monkeypatch,
            make_netbox_api,
            devices=devices,
            config_contexts_by_cluster={1: [ctx]},
        )

        assert main._generate_cluster_loopback_tasks() == {"ip_address": []}

    def test_context_without_ipv4_network_skips_cluster(
        self, roles, monkeypatch, make_netbox_api, make_device, make_cluster
    ):
        cluster = make_cluster(cluster_id=1, name="seg-a")
        devices = [
            make_device(name="node-3", role_slug="control", cluster=cluster, position=3)
        ]
        ctx = SimpleNamespace(
            name="seg-a", data={"_segment_loopback_network_ipv6": "fd93:363d:dab8::/64"}
        )
        _wire(
            monkeypatch,
            make_netbox_api,
            devices=devices,
            config_contexts_by_cluster={1: [ctx]},
        )

        assert main._generate_cluster_loopback_tasks() == {"ip_address": []}

    def test_offset_and_multiplicator_are_honored(
        self, roles, monkeypatch, make_netbox_api, make_device, make_cluster
    ):
        cluster = make_cluster(cluster_id=1, name="seg-a")
        devices = [
            make_device(name="node-3", role_slug="control", cluster=cluster, position=3)
        ]
        ctx = SimpleNamespace(
            name="seg-a",
            data={
                "_segment_loopback_network_ipv4": "10.10.128.0/24",
                "_segment_loopback_offset_ipv4": 10,
                "_segment_loopback_network_multiplicator": 4,
            },
        )
        _wire(
            monkeypatch,
            make_netbox_api,
            devices=devices,
            config_contexts_by_cluster={1: [ctx]},
        )

        # byte_4 = 3 * 4 - 1 + 10 = 21.
        assert main._generate_cluster_loopback_tasks() == {
            "ip_address": [_ip_task("10.10.128.21/32", "node-3")]
        }

    def test_invalid_ipv4_network_skips_cluster(
        self, roles, monkeypatch, make_netbox_api, make_device, make_cluster
    ):
        cluster = make_cluster(cluster_id=1, name="seg-a")
        devices = [
            make_device(name="node-3", role_slug="control", cluster=cluster, position=3)
        ]
        ctx = SimpleNamespace(
            name="seg-a", data={"_segment_loopback_network_ipv4": "not-a-network"}
        )
        _wire(
            monkeypatch,
            make_netbox_api,
            devices=devices,
            config_contexts_by_cluster={1: [ctx]},
        )

        assert main._generate_cluster_loopback_tasks() == {"ip_address": []}

    def test_invalid_ipv6_network_drops_ipv6_keeps_ipv4(
        self, roles, monkeypatch, make_netbox_api, make_device, make_cluster
    ):
        cluster = make_cluster(cluster_id=1, name="seg-a")
        devices = [
            make_device(name="node-3", role_slug="control", cluster=cluster, position=3)
        ]
        ctx = SimpleNamespace(
            name="seg-a",
            data={
                "_segment_loopback_network_ipv4": "10.10.128.0/24",
                "_segment_loopback_network_ipv6": "not-a-network",
            },
        )
        _wire(
            monkeypatch,
            make_netbox_api,
            devices=devices,
            config_contexts_by_cluster={1: [ctx]},
        )

        assert main._generate_cluster_loopback_tasks() == {
            "ip_address": [_ip_task("10.10.128.5/32", "node-3")]
        }

    def test_ineligible_device_in_eligible_cluster_is_skipped(
        self, roles, monkeypatch, make_netbox_api, make_device, make_cluster
    ):
        cluster = make_cluster(cluster_id=1, name="seg-a")
        devices = [
            make_device(
                name="node-3", role_slug="control", cluster=cluster, position=3
            ),
            # Switch role without SONiC hwsku: ineligible for a Loopback0.
            make_device(name="leaf-0", role_slug="leaf", cluster=cluster, position=5),
        ]
        ctx = SimpleNamespace(
            name="seg-a", data={"_segment_loopback_network_ipv4": "10.10.128.0/24"}
        )
        _wire(
            monkeypatch,
            make_netbox_api,
            devices=devices,
            config_contexts_by_cluster={1: [ctx]},
        )

        assert main._generate_cluster_loopback_tasks() == {
            "ip_address": [_ip_task("10.10.128.5/32", "node-3")]
        }

    def test_device_without_position_emits_nothing(
        self, roles, monkeypatch, make_netbox_api, make_device, make_cluster
    ):
        cluster = make_cluster(cluster_id=1, name="seg-a")
        devices = [
            make_device(
                name="node-x", role_slug="control", cluster=cluster, position=None
            )
        ]
        ctx = SimpleNamespace(
            name="seg-a", data={"_segment_loopback_network_ipv4": "10.10.128.0/24"}
        )
        _wire(
            monkeypatch,
            make_netbox_api,
            devices=devices,
            config_contexts_by_cluster={1: [ctx]},
        )

        assert main._generate_cluster_loopback_tasks() == {"ip_address": []}

    def test_per_cluster_exception_is_swallowed_and_next_cluster_processed(
        self, roles, monkeypatch, make_netbox_api, make_device, make_cluster, mocker
    ):
        cluster_a = make_cluster(cluster_id=1, name="seg-a")
        cluster_b = make_cluster(cluster_id=2, name="seg-b")
        devices = [
            make_device(
                name="node-a", role_slug="control", cluster=cluster_a, position=3
            ),
            make_device(
                name="node-b", role_slug="control", cluster=cluster_b, position=3
            ),
        ]
        _wire(monkeypatch, make_netbox_api, devices=devices)
        # The real helper swallows its own errors, so patch it to raise for the
        # first cluster and return a valid context for the second.
        mocker.patch.object(
            main,
            "_get_cluster_segment_config_context",
            side_effect=[
                RuntimeError("boom"),
                {"_segment_loopback_network_ipv4": "10.10.128.0/24"},
            ],
        )

        assert main._generate_cluster_loopback_tasks() == {
            "ip_address": [_ip_task("10.10.128.5/32", "node-b")]
        }

    @staticmethod
    def _segment(**data):
        return SimpleNamespace(
            name="seg-a",
            data={"_segment_loopback_network_ipv4": "10.10.128.0/24", **data},
        )

    @staticmethod
    def _bay_device(make_device, cluster, name, device_id, bay_name):
        return make_device(
            name=name,
            device_id=device_id,
            role_slug="control",
            cluster=cluster,
            parent_device=_parent(100, "hou3017", bay_name),
        )

    def test_bay_devices_get_addresses_from_chassis_position(
        self, roles, monkeypatch, make_netbox_api, make_device, make_cluster
    ):
        # The chassis has no cluster; its bays give offsets 0 and 1:
        # 17 * 2 - 1 + 0 = 33 and 17 * 2 - 1 + 1 = 34.
        cluster = make_cluster(cluster_id=1, name="seg-a")
        devices = [
            make_device(name="hou3017", device_id=100, position=17),
            self._bay_device(make_device, cluster, "mgr3017", 1, "node-1"),
            self._bay_device(make_device, cluster, "mgr3017-2", 2, "node-2"),
        ]
        _wire(
            monkeypatch,
            make_netbox_api,
            devices=devices,
            config_contexts_by_cluster={1: [self._segment()]},
        )

        assert main._generate_cluster_loopback_tasks() == {
            "ip_address": [
                _ip_task("10.10.128.33/32", "mgr3017"),
                _ip_task("10.10.128.34/32", "mgr3017-2"),
            ]
        }

    def test_bay_device_adds_segment_offset(
        self, roles, monkeypatch, make_netbox_api, make_device, make_cluster
    ):
        # 17 * 2 - 1 + 10 + 0 = 43.
        cluster = make_cluster(cluster_id=1, name="seg-a")
        devices = [
            make_device(name="hou3017", device_id=100, position=17),
            self._bay_device(make_device, cluster, "mgr3017", 1, "node-1"),
        ]
        _wire(
            monkeypatch,
            make_netbox_api,
            devices=devices,
            config_contexts_by_cluster={
                1: [self._segment(_segment_loopback_offset_ipv4=10)]
            },
        )

        assert main._generate_cluster_loopback_tasks() == {
            "ip_address": [_ip_task("10.10.128.43/32", "mgr3017")]
        }

    def test_device_type_mapping_is_fetched_once_per_chassis(
        self, roles, monkeypatch, make_netbox_api, make_device, make_cluster
    ):
        # node-1 has no entry and keeps the bay name offset 0 (33); node-2 is
        # mapped to 2: 17 * 2 - 1 + 2 = 35.
        cluster = make_cluster(cluster_id=1, name="seg-a")
        devices = [
            make_device(name="hou3017", device_id=100, position=17, device_type_id=10),
            self._bay_device(make_device, cluster, "mgr3017", 1, "node-1"),
            self._bay_device(make_device, cluster, "mgr3017-2", 2, "node-2"),
        ]
        fake_api = _wire(
            monkeypatch,
            make_netbox_api,
            devices=devices,
            config_contexts_by_cluster={1: [self._segment()]},
            device_types_by_id={
                10: SimpleNamespace(
                    custom_fields={"loopback_bay_offsets": {"node-2": 2}}
                )
            },
        )

        assert main._generate_cluster_loopback_tasks() == {
            "ip_address": [
                _ip_task("10.10.128.33/32", "mgr3017"),
                _ip_task("10.10.128.35/32", "mgr3017-2"),
            ]
        }
        assert fake_api.dcim.device_types.get_calls == [10]

    def test_rack_mounted_device_adds_custom_field_offset(
        self, roles, monkeypatch, make_netbox_api, make_device, make_cluster
    ):
        # 3 * 2 - 1 + 0 + 1 = 6.
        cluster = make_cluster(cluster_id=1, name="seg-a")
        devices = [
            make_device(
                name="node-3",
                role_slug="control",
                cluster=cluster,
                position=3,
                custom_fields={"loopback_device_offset": 1},
            )
        ]
        _wire(
            monkeypatch,
            make_netbox_api,
            devices=devices,
            config_contexts_by_cluster={1: [self._segment()]},
        )

        assert main._generate_cluster_loopback_tasks() == {
            "ip_address": [_ip_task("10.10.128.6/32", "node-3")]
        }

    def test_failed_device_type_lookup_skips_only_that_device(
        self,
        roles,
        monkeypatch,
        make_netbox_api,
        make_device,
        make_cluster,
        make_request_error,
    ):
        # The bay device comes first, so the cluster's next device is processed
        # after the skip.
        cluster = make_cluster(cluster_id=1, name="seg-a")
        devices = [
            make_device(name="hou3017", device_id=100, position=17, device_type_id=10),
            self._bay_device(make_device, cluster, "mgr3017", 1, "node-1"),
            make_device(
                name="node-3",
                device_id=2,
                role_slug="control",
                cluster=cluster,
                position=3,
            ),
        ]
        _wire(
            monkeypatch,
            make_netbox_api,
            devices=devices,
            config_contexts_by_cluster={1: [self._segment()]},
            device_types_error=make_request_error(),
        )

        assert main._generate_cluster_loopback_tasks() == {
            "ip_address": [_ip_task("10.10.128.5/32", "node-3")]
        }

    def test_bay_device_of_chassis_without_position_emits_nothing(
        self, roles, monkeypatch, make_netbox_api, make_device, make_cluster
    ):
        cluster = make_cluster(cluster_id=1, name="seg-a")
        devices = [
            make_device(name="hou3017", device_id=100, position=None),
            self._bay_device(make_device, cluster, "mgr3017", 1, "node-1"),
        ]
        _wire(
            monkeypatch,
            make_netbox_api,
            devices=devices,
            config_contexts_by_cluster={1: [self._segment()]},
        )

        assert main._generate_cluster_loopback_tasks() == {"ip_address": []}
