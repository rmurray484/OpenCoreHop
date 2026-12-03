"""Storage utility classes and functions for data acquisition."""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import List, Optional

from repeater.bridge_port import WIRE_RSSI, WIRE_SNR


@dataclass
class PacketRecord:
    """
    Data class for packet record format.
    Converts internal packet_record format to standardized publish format.
    Reusable across MQTT and other handlers.
    """

    origin: str
    origin_id: str
    timestamp: str
    type: str
    direction: str
    time: str
    date: str
    len: str
    packet_type: str
    route: str
    payload_len: str
    raw: str
    # OpenCoreHop: for a packet this node sent itself ("direction": "tx"), SNR and RSSI
    # are the level of a link that does not go through a radio (bridge_port.WIRE_*);
    # score is None, and the key is then left out rather than filled with a zero.
    SNR: Optional[str]
    RSSI: Optional[str]
    score: Optional[str]
    duration: str
    hash: str
    # Multi-radio only: which interface carried this packet. A single-radio
    # node omits both, keeping its payload byte-identical to pre-Fabric
    # builds. The ids are the operator's ``radios[].id`` values, resolved
    # against the ``radios`` map in the status message.
    rx_radio_id: Optional[str] = None
    tx_radio_ids: Optional[List[str]] = None

    @classmethod
    def from_packet_record(
        cls,
        packet_record: dict,
        origin: str,
        origin_id: str,
        include_radio_ids: bool = False,
    ) -> Optional["PacketRecord"]:
        """
        Create PacketRecord from internal packet_record format.

        The ``duration`` field is sourced from ``packet_record['airtime_ms']``,
        which RepeaterHandler._build_packet_record populates using the
        Semtech-reference time-on-air formula on the active radio settings.
        Records produced by older code paths that pre-date that field fall
        back to 0 to preserve legacy behavior.

        ``include_radio_ids`` is set by callers running more than one radio.
        On a single-radio node the ids carry no information an observer cannot
        already read from the status message, so they are left off the wire.

        Args:
            packet_record: Internal packet record dictionary
            origin: Node name
            origin_id: Public key of the node
            include_radio_ids: Emit rx_radio_id / tx_radio_ids (multi-radio nodes)

        Returns:
            PacketRecord instance or None if raw_packet is missing
        """
        if "raw_packet" not in packet_record or not packet_record["raw_packet"]:
            return None

        # Extract timestamp and format date/time
        timestamp = packet_record.get("timestamp", 0)
        dt = datetime.fromtimestamp(timestamp, tz=timezone.utc)

        # Format route type (1=Flood->F, 2=Direct->D, etc)
        route_map = {1: "F", 2: "D"}
        route = route_map.get(packet_record.get("route", 0), str(packet_record.get("route", 0)))

        airtime_ms = float(packet_record.get("airtime_ms", 0.0) or 0.0)

        rx_radio_id = None
        tx_radio_ids = None
        if include_radio_ids:
            rx_radio_id = packet_record.get("rx_radio_id") or None
            tx_radio_ids = cls._tx_radio_ids(packet_record)

        # OpenCoreHop: an advert this node sent to its neighbours is reported as sent,
        # never as heard. No radio measured it: it carries the level every link that
        # does not go through a radio is reported at (WIRE_RSSI, WIRE_SNR), as the
        # bridge port does for a packet that came up the wire.
        own_send = cls.is_own_send(packet_record)

        return cls(
            origin=origin,
            origin_id=origin_id,
            timestamp=dt.isoformat(),
            type="PACKET",
            direction="tx" if own_send else "rx",
            time=dt.strftime("%H:%M:%S"),
            date=dt.strftime("%-d/%-m/%Y"),
            len=str(len(packet_record["raw_packet"]) // 2),
            packet_type=str(packet_record.get("type", 0)),
            route=route,
            payload_len=str(packet_record.get("payload_length", 0)),
            raw=packet_record["raw_packet"],
            SNR=str(WIRE_SNR) if own_send else str(packet_record.get("snr", 0)),
            RSSI=str(WIRE_RSSI) if own_send else str(packet_record.get("rssi", 0)),
            score=None if own_send else str(int((packet_record.get("score", 0) or 0) * 1000)),
            duration=str(int(round(airtime_ms))),
            hash=packet_record.get("packet_hash", ""),
            rx_radio_id=rx_radio_id,
            tx_radio_ids=tx_radio_ids,
        )

    # Payload type of an advert, and the routes that stay with the direct neighbours.
    _ADVERT = 4
    _NOT_RELAYED = (2, 3)  # DIRECT, TRANSPORT_DIRECT

    @staticmethod
    def is_own_send(packet_record: dict) -> bool:
        """True for an advert this node sent to its direct neighbours for one of its identities.

        OpenCoreHop. Its own periodic advert, a room's, a companion's: a zero-hop
        advert is never relayed, so no observer but this node can ever report it.
        Without it an observer that also hosts the repeater, the rooms and the
        companions says nothing about any of them, and they look silent on a map
        fed by MQTT though they advertise every few hours. The radio never received
        the packet: it is reported as sent, at the level of a link that does not go
        through a radio (see ``from_packet_record``).

        This is what MeshCore's own observer firmware reports of itself, and no more:
        - a flood this node originates is not reported as sent. A neighbour repeats
          it, it comes back, and it is reported as heard, with a real signal level;
          a broker that keeps one observation per packet and observer would
          otherwise keep the empty one and drop the real one;
        - a relayed packet was heard first, and is reported as heard;
        - messages, acknowledgements and requests made here are not reported.
        """
        if not packet_record.get("transmitted"):
            return False
        if packet_record.get("rssi") is not None or packet_record.get("snr") is not None:
            return False
        if not (packet_record.get("local_origin") or packet_record.get("local_transmission")):
            return False
        return (
            packet_record.get("type") == PacketRecord._ADVERT
            and packet_record.get("route") in PacketRecord._NOT_RELAYED
        )

    @staticmethod
    def _tx_radio_ids(packet_record: dict) -> Optional[List[str]]:
        """Every radio that successfully transmitted this packet, or None.

        Always a list, even for the single egress of a non-bridge TX, so a
        consumer never has to branch on the JSON type. A packet this node
        heard but did not repeat has no egress at all: the key is then absent
        rather than empty, which is the same statement the record makes.
        """
        ids = packet_record.get("tx_radio_ids")
        if isinstance(ids, (list, tuple)):
            resolved = [str(value) for value in ids if value]
            return resolved or None
        primary = packet_record.get("tx_radio_id")
        return [str(primary)] if primary else None

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization.

        Unset optional fields are dropped so a single-radio node publishes the
        exact payload it did before multi-radio attribution existed.
        """
        return {key: value for key, value in asdict(self).items() if value is not None}
