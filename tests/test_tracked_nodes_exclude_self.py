"""The node does not list its own repeater, rooms and companions among the nodes it tracks (OpenCoreHop)."""

from repeater.web.api_endpoints import APIEndpoints


def _api(own):
    api = APIEndpoints.__new__(APIEndpoints)
    api._other_identity_pubkeys = lambda index: set(own)
    return api


def test_own_identities_are_left_out_whatever_the_letter_case():
    heard = [
        {"pubkey": "0ABC", "node_name": "moi"},
        {"pubkey": "6eb4", "node_name": "mon salon"},
        {"pubkey": "ffee", "node_name": "voisin"},
    ]
    assert _api({"0abc", "6EB4"})._without_own_identities(heard) == [
        {"pubkey": "ffee", "node_name": "voisin"}
    ]


def test_nothing_is_dropped_when_the_node_cannot_tell_its_identities():
    heard = [{"pubkey": "0abc"}, {"node_name": "sans clé"}, None]
    assert _api(set())._without_own_identities(heard) == heard
    api = APIEndpoints.__new__(APIEndpoints)
    api._other_identity_pubkeys = lambda index: 1 / 0
    assert api._without_own_identities(heard) == heard
    assert _api({"0abc"})._without_own_identities(None) is None
