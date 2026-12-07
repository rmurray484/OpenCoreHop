"""Who a packet is from and for, by whole public key, when this node can tell.

A MeshCore datagram (request, response, text message, path) names its two ends by the first
byte of their public keys only, so several nodes can fit one end. When one end is an identity
hosted here (the repeater, a room, a companion), this node holds its private key, and only the
secret it shares with the real other end opens the packet: its two-byte MAC checks out. Trying
each known node that has the right first byte finds that end, the way a MeshCore radio picks
the contact that sent it a message. A login (ANON_REQ) carries its sender's whole key; the same
check finds which local identity it was for, or, for a login sent from here, which remote node.

A channel packet names its channel by one byte of the channel key's hash. When a companion
hosted here has that channel, its key opens the packet (the MAC checks out): the channel's name
is then known, and for a text message the sender's name, which the text starts with ("Name:
text"). Only those two names are kept, never the message.

What this finds is for this node's own screens only: the storage collector keeps it out of
everything published (MQTT, Glass), where it would tell an observer who talks to whom, which
the packet alone does not.
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from openhop_core.protocol.crypto import CryptoUtils
from openhop_core.protocol.identity import Identity
from openhop_core.protocol.utils import derive_channel_hash, normalize_channel_secret

logger = logging.getLogger("PacketPeers")

# Request, response, text message, path: dest hash (1) + src hash (1) + MAC + ciphertext.
DATAGRAM_TYPES = frozenset({0x00, 0x01, 0x02, 0x08})
ADVERT_TYPE = 0x04
ANON_REQ_TYPE = 0x07
# Channel text and channel data: channel hash (1) + MAC + ciphertext.
GROUP_TEXT_TYPE = 0x05
GROUP_DATA_TYPE = 0x06
KEY_SIZE = 32
NAME_MAX = 64

Ends = Tuple[Optional[str], Optional[str]]
NO_ENDS: Ends = (None, None)
ChannelNames = Tuple[Optional[str], Optional[str]]
NO_CHANNEL: ChannelNames = (None, None)

# What describe() returns, all for this node's own screens only.
LOCAL_FIELDS = ("src_key", "dst_key", "channel_name", "sender_name")


class PacketPeerResolver:
    """Find the whole keys of a packet's ends from the packet and this node's own keys.

    ``local_identities`` returns the identities hosted here (objects with ``get_public_key``
    and ``get_private_key``); one whose private key stays in a modem is skipped.
    ``known_keys`` returns the public keys (bytes or hex) of the nodes this node has heard.
    ``channels`` returns the channels the companions hosted here have (objects with ``name``
    and ``secret``, or (name, secret) pairs).
    All are read again at most every ``refresh_seconds``.
    """

    MAX_SECRETS = 4096

    def __init__(
        self,
        local_identities: Callable[[], Iterable],
        known_keys: Callable[[], Iterable],
        refresh_seconds: float = 60.0,
        channels: Optional[Callable[[], Iterable]] = None,
    ):
        self._local_identities_fn = local_identities
        self._known_keys_fn = known_keys
        self._channels_fn = channels
        self._refresh_seconds = refresh_seconds
        self._loaded_at = float("-inf")
        self._locals: List[Tuple[bytes, bytes]] = []  # (public key, X25519 private key)
        self._known: List[bytes] = []
        self._secrets: Dict[Tuple[bytes, bytes], bytes] = {}
        self._channels: List[Tuple[int, str, bytes]] = []  # (hash byte, name, 32-byte key)

    # -- what this node knows -------------------------------------------------------------

    def _refresh(self) -> None:
        now = time.monotonic()
        if now - self._loaded_at < self._refresh_seconds:
            return
        self._loaded_at = now
        locals_: List[Tuple[bytes, bytes]] = []
        try:
            for identity in self._local_identities_fn() or ():
                try:
                    public = bytes(identity.get_public_key())
                    private = bytes(identity.get_private_key())
                except Exception:  # nosec B112 - a key held by a modem cannot be used here
                    continue
                if len(public) == KEY_SIZE and private:
                    locals_.append((public, private))
        except Exception as e:
            logger.debug("Local identities unavailable: %s", e)
        known: Dict[bytes, None] = {}
        try:
            for key in self._known_keys_fn() or ():
                raw = _as_key(key)
                if raw is not None:
                    known[raw] = None
        except Exception as e:
            logger.debug("Known nodes unavailable: %s", e)
        for public, _private in locals_:
            known[public] = None
        self._locals = locals_
        self._known = list(known)
        self._channels = self._load_channels()

    def _load_channels(self) -> List[Tuple[int, str, bytes]]:
        if self._channels_fn is None:
            return []
        channels: Dict[bytes, Tuple[int, str, bytes]] = {}
        try:
            found = list(self._channels_fn() or ())
        except Exception as e:
            logger.debug("Channels unavailable: %s", e)
            return []
        for channel in found:
            try:
                if isinstance(channel, (tuple, list)):
                    name, secret = channel[0], channel[1]
                else:
                    name, secret = getattr(channel, "name", None), getattr(channel, "secret", None)
                if isinstance(secret, str):
                    secret = bytes.fromhex(secret)
                key = normalize_channel_secret(bytes(secret or b""))
            except (TypeError, ValueError):
                continue
            if key == bytes(KEY_SIZE) or key in channels:
                continue
            label = str(name or "").strip()[:NAME_MAX] or None
            channels[key] = (derive_channel_hash(key), label, key)
        return list(channels.values())

    def _secret(self, local_public: bytes, local_private: bytes, peer: bytes) -> Optional[bytes]:
        pair = (local_public, peer)
        secret = self._secrets.get(pair)
        if secret is None:
            try:
                secret = Identity(peer).calc_shared_secret(local_private)
            except Exception:
                return None
            if len(self._secrets) >= self.MAX_SECRETS:
                self._secrets.clear()
            self._secrets[pair] = secret
        return secret

    def _opens(self, local: Tuple[bytes, bytes], peer: bytes, data: bytes) -> bool:
        secret = self._secret(local[0], local[1], peer)
        if not secret:
            return False
        try:
            CryptoUtils.mac_then_decrypt(secret[:16], secret, data)
            return True
        except Exception:
            return False

    def _find(self, local_byte: int, peer_byte: int, data: bytes, peer_key: Optional[bytes] = None):
        """The (local, peer) pair whose secret opens ``data``, or None.

        ``peer_key`` fixes the peer when the packet carries its whole key.
        """
        for local in self._locals:
            if local[0][0] != local_byte:
                continue
            peers = [peer_key] if peer_key is not None else self._known
            for peer in peers:
                if peer[0] != peer_byte or peer == local[0]:
                    continue
                if self._opens(local, peer, data):
                    return local[0], peer
        return None

    # -- the packet -----------------------------------------------------------------------

    def resolve(self, payload_type: int, payload) -> Ends:
        """Return (src_key, dst_key) as upper-case hex, None where this node cannot tell."""
        try:
            data = bytes(payload or b"")
        except (TypeError, ValueError):
            return NO_ENDS
        if payload_type == ADVERT_TYPE:
            return (data[:KEY_SIZE].hex().upper(), None) if len(data) >= KEY_SIZE else NO_ENDS
        if payload_type == ANON_REQ_TYPE:
            return self._resolve_anon_req(data)
        if payload_type in DATAGRAM_TYPES:
            return self._resolve_datagram(data)
        return NO_ENDS

    def resolve_hex(self, payload_type, payload_hex) -> Ends:
        """:meth:`resolve` for a stored packet, whose payload is hex text."""
        try:
            return self.resolve(int(payload_type), bytes.fromhex(payload_hex or ""))
        except (TypeError, ValueError):
            return NO_ENDS

    def channel(self, payload_type: int, payload) -> ChannelNames:
        """Return (channel name, sender name) for a channel packet a hosted companion can open.

        The sender's name is found in a text message only; the text itself is not kept.
        """
        if payload_type not in (GROUP_TEXT_TYPE, GROUP_DATA_TYPE):
            return NO_CHANNEL
        try:
            data = bytes(payload or b"")
        except (TypeError, ValueError):
            return NO_CHANNEL
        if len(data) < 4:
            return NO_CHANNEL
        self._refresh()
        channel_hash, sealed = data[0], data[1:]
        for hash_byte, name, key in self._channels:
            if hash_byte != channel_hash:
                continue
            try:
                plaintext = CryptoUtils.mac_then_decrypt(key[:16], key, sealed)
            except Exception:  # nosec B112 - another channel with the same hash byte
                continue
            sender = _sender_name(plaintext) if payload_type == GROUP_TEXT_TYPE else None
            return name, sender
        return NO_CHANNEL

    def describe(self, payload_type: int, payload) -> Dict[str, Optional[str]]:
        """Everything this node can tell about a packet's ends, by field (see LOCAL_FIELDS)."""
        src_key, dst_key = self.resolve(payload_type, payload)
        channel_name, sender_name = self.channel(payload_type, payload)
        return {
            "src_key": src_key,
            "dst_key": dst_key,
            "channel_name": channel_name,
            "sender_name": sender_name,
        }

    def describe_hex(self, payload_type, payload_hex) -> Dict[str, Optional[str]]:
        """:meth:`describe` for a stored packet, whose payload is hex text."""
        try:
            return self.describe(int(payload_type), bytes.fromhex(payload_hex or ""))
        except (TypeError, ValueError):
            return dict.fromkeys(LOCAL_FIELDS)

    def _resolve_datagram(self, data: bytes) -> Ends:
        if len(data) < 4:
            return NO_ENDS
        self._refresh()
        dst_byte, src_byte, sealed = data[0], data[1], data[2:]
        found = self._find(dst_byte, src_byte, sealed)  # for an identity hosted here
        if found:
            local, peer = found
            return peer.hex().upper(), local.hex().upper()
        found = self._find(src_byte, dst_byte, sealed)  # sent by an identity hosted here
        if found:
            local, peer = found
            return local.hex().upper(), peer.hex().upper()
        return NO_ENDS

    def _resolve_anon_req(self, data: bytes) -> Ends:
        if len(data) < 1 + KEY_SIZE + 2:
            return NO_ENDS
        dst_byte, sender, sealed = data[0], data[1 : 1 + KEY_SIZE], data[1 + KEY_SIZE :]
        sender_hex = sender.hex().upper()
        self._refresh()
        found = self._find(dst_byte, sender[0], sealed, peer_key=sender)  # a login to us
        if found:
            return sender_hex, found[0].hex().upper()
        own = next((local for local in self._locals if local[0] == sender), None)
        if own is not None:  # a login sent from here
            for peer in self._known:
                if peer[0] == dst_byte and peer != sender and self._opens(own, peer, sealed):
                    return sender_hex, peer.hex().upper()
        return sender_hex, None


def _sender_name(plaintext: bytes) -> Optional[str]:
    """The name a channel text message starts with: timestamp (4), flags (1), "Name: text"."""
    if len(plaintext) < 5 or plaintext[4] >> 2:
        return None  # not a plain text message
    body = plaintext[5:].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    if ": " not in body:
        return None
    name = body.split(": ", 1)[0].strip()
    return name[:NAME_MAX] or None


def _as_key(key) -> Optional[bytes]:
    if isinstance(key, (bytes, bytearray)):
        raw = bytes(key)
    else:
        try:
            raw = bytes.fromhex(str(key))
        except ValueError:
            return None
    return raw if len(raw) == KEY_SIZE else None
