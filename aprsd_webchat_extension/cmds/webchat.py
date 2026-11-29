import datetime
import json
import logging
import queue
import signal
import socket
import sys
import threading
import time
from urllib.parse import urlparse

import aprsd
import click
import flask
import timeago
import wrapt
from aprsd import cli_helper, client, packets, plugin_utils, stats, threads, utils
from aprsd import utils as aprsd_utils
from aprsd.client.client import APRSDClient
from aprsd.main import cli
from aprsd.packets import collector as packets_collector
from aprsd.threads import aprsd as aprsd_threads
from aprsd.threads import keepalive, rx, service, tx
from aprsd.threads import stats as stats_thread
from aprsd.utils import objectstore
from cachetools import TTLCache
from flask_httpauth import HTTPBasicAuth
from flask_socketio import Namespace, SocketIO
from haversine import haversine
from oslo_config import cfg

import aprsd_webchat_extension
from aprsd_webchat_extension import utils as webchat_utils

try:
    from aprsd_gps_extension.stats import GPSStats
except Exception:
    GPSStats = None

CONF = cfg.CONF
LOG = logging.getLogger()
auth = HTTPBasicAuth()
socketio = None
# for the gps extension thread to notify
# when the settings have changed.
notify_queue = queue.Queue()

# List of callsigns that we don't want to track/fetch their location
callsign_no_track = [
    "APDW16",
    "ANSRVR",
    "APRSPH",
    "BLN0",
    "BLN1",
    "BLN2",
    "BLN3",
    "BLN4",
    "BLN5",
    "BLN6",
    "BLN7",
    "BLN8",
    "BLN9",
]

# Callsign location information
# callsign: {lat: 0.0, long: 0.0, last_update: datetime}
# Capped at 2000 entries; entries expire after 24 hours of inactivity.
callsign_locations: TTLCache = TTLCache(maxsize=2000, ttl=86400)

flask_app = flask.Flask(
    "aprsd_webchat_extension",
    static_url_path="/static",
    static_folder="web/chat/static",
    template_folder="web/chat/templates",
)
flask_app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0


def _disconnect_socketio_clients():
    """Close all connected clients without blocking on queued packets.

    eventlet.wsgi.server waits for all active connections to finish before
    exiting, on any exception (including SystemExit). An open browser
    WebSocket is a long-running connection, so without an explicit disconnect
    the shutdown hangs until the client connection closes (~20s).

    engineio socket.close() defaults to wait=True, which calls queue.join()
    and blocks until an in-flight HTTP long-poll GET consumes the queued CLOSE
    packet. An idle polling client with no GET in progress would stall
    shutdown indefinitely, so close with wait=False.
    """
    global socketio
    if socketio is None:
        return
    server = getattr(socketio, "server", None)
    if server is None:
        return
    eio = getattr(server, "eio", None)
    if eio is None:
        return
    sockets = getattr(eio, "sockets", None) or {}
    for client_socket in list(sockets.values()):
        try:
            client_socket.close(wait=False)
        except Exception as ex:
            LOG.warning(f"Error closing socketio client: {ex}")


def signal_handler(sig, frame):
    """Handle SIGINT/SIGTERM and shut down gracefully.

    Stops all stats collectors and APRSD threads, then (on the exiting
    signal path only) closes connected webchat clients nonblocking and
    exits the process. When the signal arrives from a subprocess frame
    the handler returns without exiting or disconnecting clients.
    """
    LOG.warning(
        f"Ctrl+C, Sending all threads({len(threads.APRSDThreadList())}) exit! "
        f"Can take up to 10 seconds {datetime.datetime.now()}",
    )
    stats.stats_collector.stop_all()
    threads.APRSDThreadList().stop_all()
    if "subprocess" not in str(frame):
        _disconnect_socketio_clients()
        time.sleep(1.5)
        LOG.info("Telling flask to bail.")
        sys.exit(0)


def _is_aprsd_gps_extension_installed():
    try:
        import aprsd_gps_extension  # noqa: F401

        return True
    except ImportError:
        return False


def _is_gps_extension_active():
    """Check if the GPS extension is both installed and enabled.

    Use this for all behavioral decisions (which threads to start,
    whether to read live GPS data, etc.).  When the extension is
    installed but disabled it should behave as if it is not installed.
    """
    if not _is_aprsd_gps_extension_installed():
        return False
    try:
        return bool(CONF.aprsd_gps_extension.enabled)
    except (cfg.NoSuchOptError, AttributeError):
        return False


def _is_extension_enabled():
    """Check if the extension is enabled in config.

    When false, `aprsd webchat` exits before starting the web server or
    any APRS threads.
    """
    return bool(CONF.aprsd_webchat_extension.enabled)


class WebChatPacketMonitor:
    """Class to monitor packets for the webchat UI radio icon blinking."""

    def is_enabled(self) -> bool:
        # Required by aprsd's PacketMonitor protocol. The collector calls
        # this per packet; we are only registered when we are enabled.
        return True

    def rx(self, packet: packets.Packet):
        if getattr(packet, "to_call", None) == CONF.callsign:
            self._notify("rx_pkt", packet)

    def tx(self, packet: packets.Packet):
        if getattr(packet, "from_call", None) == CONF.callsign:
            self._notify("tx_pkt", packet)

    @staticmethod
    def _notify(event, packet):
        # The UI only reads _type/from_call/to_call. packet.__dict__ holds
        # values Socket.IO cannot encode (e.g. Position, raw_dict).
        socketio.emit(
            event,
            {
                "_type": getattr(packet, "_type", type(packet).__name__),
                "from_call": getattr(packet, "from_call", None),
                "to_call": getattr(packet, "to_call", None),
            },
            namespace="/sendmsg",
        )

    def flush(self):
        pass

    def load(self):
        pass


class SentMessages:
    _instance = None
    lock = threading.Lock()

    data = {}

    def __new__(cls, *args, **kwargs):
        """This magic turns this into a singleton."""
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def is_initialized(self):
        return True

    @wrapt.synchronized(lock)
    def add(self, msg):
        self.data[msg.msgNo] = msg.__dict__

    @wrapt.synchronized(lock)
    def __len__(self):
        return len(self.data.keys())

    @wrapt.synchronized(lock)
    def get(self, id):
        if id in self.data:
            return self.data[id]

    @wrapt.synchronized(lock)
    def get_all(self):
        return self.data

    @wrapt.synchronized(lock)
    def set_status(self, id, status):
        if id in self.data:
            self.data[id]["last_update"] = str(datetime.datetime.now())
            self.data[id]["status"] = status

    @wrapt.synchronized(lock)
    def ack(self, id):
        """The message got an ack!"""
        if id in self.data:
            self.data[id]["last_update"] = str(datetime.datetime.now())
            self.data[id]["ack"] = True

    @wrapt.synchronized(lock)
    def reply(self, id, packet):
        """We got a packet back from the sent message."""
        if id in self.data:
            self.data[id]["reply"] = packet


def _build_location_from_repeat(message):
    # This is a location message Format is
    # ^ld^callsign:latitude,longitude,altitude,course,speed,timestamp[,symbol]
    a = message.split(":")
    LOG.debug(f"_build_location_from_repeat parts: {a}")
    if len(a) == 2:
        callsign = a[0].replace("^ld^", "")
        b = a[1].split(",")
        LOG.debug(f"_build_location_from_repeat fields: {b}")
        if len(b) >= 6:
            lat = float(b[0])
            lon = float(b[1])
            alt = float(b[2])
            course = float(b[3])
            speed = float(b[4])
            time = int(b[5])
            compass_bearing = aprsd_utils.degrees_to_cardinal(course)
            data = {
                "callsign": callsign,
                "lat": lat,
                "lon": lon,
                "altitude": alt,
                "course": course,
                "compass_bearing": compass_bearing,
                "speed": speed,
                "lasttime": time,
                "timeago": timeago.format(time),
            }
            # Optional symbol field (future-proofing for ^ld^ with symbol)
            if len(b) >= 7:
                data["symbol"] = b[6]
            LOG.debug(f"Location data from REPEAT {data}")
            return data


def _calculate_location_data(location_data):
    """Calculate all of the location data from data from aprs.fi or REPEAT."""
    lat = float(location_data["lat"])
    lon = float(location_data["lon"])
    alt = float(location_data["altitude"])
    speed = location_data["speed"]
    lasttime = location_data["lasttime"]
    timeago_str = location_data.get(
        "timeago",
        timeago.format(lasttime),
    )
    # now calculate distance from our own location
    distance = 0
    # if we have the gps extension installed and enabled, then we can use the gps extension to get the location data.
    if _is_gps_extension_active():
        gps_stats = GPSStats().stats(serializable=True)
        if gps_stats.get("fix"):
            our_lat = gps_stats.get("latitude")
            our_lon = gps_stats.get("longitude")
        else:
            our_lat = _get_latitude()
            our_lon = _get_longitude()
    else:
        our_lat = _get_latitude()
        our_lon = _get_longitude()

    our_lat = float(our_lat)
    our_lon = float(our_lon)

    if our_lat and our_lon:
        distance = haversine((our_lat, our_lon), (lat, lon))
        bearing = aprsd_utils.calculate_initial_compass_bearing(
            (our_lat, our_lon),
            (lat, lon),
        )
        compass_bearing = aprsd_utils.degrees_to_cardinal(bearing)
    else:
        distance = -1
        bearing = 0
        compass_bearing = "N"

    return {
        "callsign": location_data["callsign"],
        "lat": lat,
        "lon": lon,
        "altitude": alt,
        "course": f"{bearing:0.1f}",
        "compass_bearing": compass_bearing,
        "speed": speed,
        "lasttime": lasttime,
        "timeago": timeago_str,
        "distance": f"{distance:0.1f}",
    }


def send_location_data_to_browser(location_data):
    global socketio
    callsign = location_data["callsign"]
    LOG.info(f"Got location for {callsign} {callsign_locations[callsign]}")
    socketio.emit(
        "callsign_location",
        callsign_locations[callsign],
        namespace="/sendmsg",
    )


def populate_callsign_location(callsign, data=None):
    """Populate the location for the callsign.

    if data is passed in, then we have the location already from
    an APRS packet.  If data is None, then we need to fetch the
    location from aprs.fi or REPEAT.
    """
    global socketio
    """Fetch the location for the callsign."""
    LOG.debug(f"populate_callsign_location {callsign}")
    if data:
        location_data = _calculate_location_data(data)
        callsign_locations[callsign] = location_data
        send_location_data_to_browser(location_data)
        return

    # First we are going to try to get the location from aprs.fi
    # if there is no internets, then this will fail and we will
    # fallback to calling REPEAT for the location for the callsign.
    fallback = False
    if not CONF.aprs_fi.apiKey:
        LOG.warning(
            "Config aprs_fi.apiKey is not set. Can't get location from aprs.fi "
            " falling back to sending REPEAT to get location.",
        )
        fallback = True
    else:
        try:
            aprs_data = plugin_utils.get_aprs_fi(CONF.aprs_fi.apiKey, callsign)
            if not len(aprs_data["entries"]):
                LOG.error("Didn't get any entries from aprs.fi")
                return
            lat = float(aprs_data["entries"][0]["lat"])
            lon = float(aprs_data["entries"][0]["lng"])
            try:  # altitude not always provided
                alt = float(aprs_data["entries"][0]["altitude"])
            except Exception:
                alt = 0
            location_data = {
                "callsign": callsign,
                "lat": lat,
                "lon": lon,
                "altitude": alt,
                "lasttime": int(aprs_data["entries"][0]["lasttime"]),
                "course": float(aprs_data["entries"][0].get("course", 0)),
                "speed": float(aprs_data["entries"][0].get("speed", 0)),
            }
            location_data = _calculate_location_data(location_data)
            callsign_locations[callsign] = location_data
            send_location_data_to_browser(location_data)
            return
        except Exception as ex:
            LOG.error(f"Failed to fetch aprs.fi '{ex}'")
            LOG.error(ex)
            fallback = True

    if fallback:
        # We don't have the location data
        # and we can't get it from aprs.fi
        # Send a special message to REPEAT to get the location data
        LOG.info(f"Sending REPEAT to get location for callsign {callsign}.")
        tx.send(
            packets.MessagePacket(
                from_call=CONF.callsign,
                to_call="REPEAT",
                message_text=f"ld {callsign}",
            ),
        )


def is_hotg_message(from_call, message_text):
    """Check if a message is an ANSRVR HOTG group relay.

    Matches either:
    - Source is ANSRVR and content contains ':' (traditional relay format)
    - Content starts with 'N:HOTG' (ANSRVR notification relay format)
    """
    if not message_text:
        return False
    # Traditional ANSRVR relay: source=ANSRVR, content="CALL: msg"
    if from_call and from_call.upper() == "ANSRVR" and ":" in message_text:
        return True
    # ANSRVR notification relay: content starts with N:HOTG
    upper = message_text.upper()
    if upper.startswith("N:HOTG ") or upper.startswith("N:HOTG:"):
        return True
    return False


def parse_hotg_message(from_call, message_text):
    """Parse an ANSRVR HOTG relay message.

    Returns dict with 'sender' and 'message' keys, or None if parse fails.
    Two formats:
    - Traditional: source=ANSRVR, content="SENDERCALL: their message"
    - Notification: content="N:HOTG their message" (source is original sender)
    """
    if not message_text:
        return None

    upper = message_text.upper()

    # Try notification format first: N:HOTG message or N:HOTG:message
    for prefix in ["N:HOTG ", "N:HOTG:"]:
        if upper.startswith(prefix):
            content = message_text[len(prefix) :].strip()
            if content and from_call:
                return {
                    "sender": from_call.upper(),
                    "message": content,
                }
            return None

    # Traditional format: SENDERCALL: their message
    if from_call and from_call.upper() == "ANSRVR" and ":" in message_text:
        colon_idx = message_text.index(":")
        sender = message_text[:colon_idx].strip()
        content = message_text[colon_idx + 1 :].strip()
        if sender:
            return {
                "sender": sender.upper(),
                "message": content,
            }

    return None


def is_ansrvr_confirmation(from_call, message_text):
    """Check if a message is an ANSRVR/APRSPH confirmation."""
    if not from_call or not message_text:
        return False
    upper_from = from_call.upper()
    if upper_from in ("ANSRVR", "APRSPH"):
        lower = message_text.lower()
        if any(
            kw in lower
            for kw in (
                "subscribed",
                "joined",
                "unsubscribed",
                "left",
                "logged",
                "confirmed",
            )
        ):
            return True
    return False


class WebChatProcessPacketThread(rx.APRSDProcessPacketThread):
    """Class that handles packets being sent to us."""

    def __init__(self, packet_queue, socketio):
        self.socketio = socketio
        self.connected = False
        super().__init__(packet_queue)

    def process_ack_packet(self, packet: packets.AckPacket):
        super().process_ack_packet(packet)
        ack_num = packet.get("msgNo")
        SentMessages().ack(ack_num)
        if msg := SentMessages().get(ack_num):
            LOG.debug(f"Sending ack to browser {msg} for ack {ack_num}")
            self.socketio.emit(
                "ack",
                msg,
                namespace="/sendmsg",
            )
        else:
            LOG.error(f"No message found for ack {ack_num} in SentMessages")
        self.got_ack = True

    def process_our_message_packet(self, packet: packets.MessagePacket):
        global callsign_locations
        # ok lets see if we have the location for the
        # person we just sent a message to.
        from_call = packet.get("from_call").upper()
        if from_call == "REPEAT":
            # We got a message from REPEAT.  Is this a location message?
            message = packet.get("message_text")
            if message.startswith("^ld^"):
                location_data = _build_location_from_repeat(message)
                callsign = location_data["callsign"]
                location_data = _calculate_location_data(location_data)
                callsign_locations[callsign] = location_data
                send_location_data_to_browser(location_data)
                return
        # Check for APRSThursday HOTG messages (only when feature is enabled)
        message_text = packet.get("message_text", "")
        if CONF.aprsd_webchat_extension.enable_aprsthursday:
            if is_hotg_message(from_call, message_text):
                parsed = parse_hotg_message(from_call, message_text)
                if parsed:
                    LOG.info(
                        f"APRSThursday HOTG message from {parsed['sender']}: {parsed['message']}"
                    )
                    self.socketio.emit(
                        "aprsthursday_message",
                        {
                            "sender": parsed["sender"],
                            "message": parsed["message"],
                            "timestamp": str(
                                datetime.datetime.now(datetime.timezone.utc).isoformat()
                            ),
                            "raw_packet": packet.get("raw", ""),
                        },
                        namespace="/sendmsg",
                    )
                return
            # Check for ANSRVR/APRSPH confirmation messages
            if is_ansrvr_confirmation(from_call, message_text):
                lower = message_text.lower()
                if "unsubscribed" in lower or "left" in lower:
                    conf_type = "unsubscribed"
                elif "subscribed" in lower or "joined" in lower:
                    conf_type = "subscribed"
                else:
                    conf_type = "logged"
                self.socketio.emit(
                    "aprsthursday_confirmation",
                    {
                        "type": conf_type,
                        "message": message_text,
                    },
                    namespace="/sendmsg",
                )
                return
        elif (
            from_call not in callsign_locations
            and from_call not in callsign_no_track
            and APRSDClient().driver.transport
            in [client.TRANSPORT_APRSIS, client.TRANSPORT_FAKE]
        ):
            # We have to ask aprs for the location for the callsign
            # We send a message packet to wb4bor-11 asking for location.
            populate_callsign_location(from_call)
        # Send the packet to the browser.
        self.socketio.emit(
            "new",
            packet.__dict__,
            namespace="/sendmsg",
        )


class BeaconSettingsStore(objectstore.ObjectStoreMixin):
    """Persist beacon settings across restarts (non-GPS extension path).

    Stores user-modified beacon settings from the webchat UI to disk.
    On startup, persisted settings take precedence over CONF values.
    Saved to: {CONF.save_location}/beaconsettingsstore.json
    """

    _instance = None
    data: dict = {}

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance.lock = threading.RLock()
            cls._instance.data = {}
        return cls._instance

    def get(self, key, default=None):
        """Get a persisted setting, or return default if not set."""
        with self.lock:
            return self.data.get(key, default)

    def update_from_message(self, message):
        """Update settings from a beaconing_settings_changed message."""
        with self.lock:
            self.data["beacon_type"] = message.get("beacon_type")
            self.data["beacon_interval"] = message.get("beacon_interval")
        self.save()
        LOG.info(f"Beacon settings persisted: {self.data}")


class NonGPSExtensionBeaconThread(aprsd_threads.APRSDThread):
    """Beacon thread for when the gps extension is not installed."""

    def __init__(self, notify_queue):
        super().__init__("BeaconSendThread")
        self.notify_queue = notify_queue

        # Load persisted settings from disk, falling back to CONF values
        settings_store = BeaconSettingsStore()
        settings_store.load()
        self.beacon_interval = settings_store.get(
            "beacon_interval",
            CONF.aprsd_webchat_extension.beacon_interval,
        )
        self.beacon_type = settings_store.get("beacon_type", "none")
        if len(settings_store) > 0:
            LOG.info(f"Loaded persisted beacon settings: {settings_store.data}")

        # Make sure Latitude and Longitude are set.
        if not _get_latitude() or not _get_longitude():
            LOG.error(
                "Latitude and Longitude are not set in the config file."
                "Beacon will not be sent and thread is STOPPED.",
            )
            self.stop()
        LOG.info(
            "Beacon thread is running and will send "
            f"beacons every {self.beacon_interval} seconds.",
        )

    def update_settings(self, message):
        self.beacon_type = message.get("beacon_type")
        self.beacon_interval = message.get("beacon_interval")
        # Persist settings to disk
        BeaconSettingsStore().update_from_message(message)

    def get_gps_settings(self):
        LOG.info("Getting GPS settings")
        self.notify_queue.put(
            {"message": "gps_settings", "settings": self.get_settings()}
        )

    def get_settings(self):
        return {
            "beacon_type": self.beacon_type,
            "beacon_interval": self.beacon_interval,
        }

    def loop(self):
        # First check if the notify queue has a message
        if not self.notify_queue.empty():
            message = self.notify_queue.get_nowait()
            LOG.info(f"Notify queue message: {message}")
            match message.get("message"):
                case "get_gps_settings":
                    self.get_gps_settings()
                case "beaconing_settings_changed":
                    self.update_settings(message)
                case _:
                    LOG.warning(f"Unknown message: {message}")
                    self.notify_queue.put(message)

        # we only send beacons if the beacon type is interval.
        # since we only have hard coded lat/lon in the config
        if self.beacon_type != "interval":
            time.sleep(1)
            return True

        # Only dump out the stats every N seconds
        if self.loop_count % self.beacon_interval == 0:
            pkt = packets.core.BeaconPacket(
                from_call=CONF.callsign,
                to_call="APRS",
                latitude=float(CONF.latitude),
                longitude=float(CONF.longitude),
                comment="APRSD GPS Beacon",
                symbol=CONF.beacon_symbol,
            )
            try:
                # Only send it once
                pkt.retry_count = 1
                tx.send(pkt, direct=True)
            except Exception as e:
                LOG.error(f"Failed to send beacon: {e}")
                APRSDClient().reset()
                time.sleep(5)

        time.sleep(1)
        return True


class LocationProcessingThread(aprsd_threads.APRSDThread):
    """Class to handle the location processing."""

    def __init__(self, notify_queue):
        super().__init__("LocationProcessingThread")
        self.notify_queue = notify_queue
        self.last_gps_fix = False
        self.last_gps_sent_time = None

    def _should_send_gps_stats(self, gps_stats):
        # Always send on first check (no previous send recorded)
        if self.last_gps_sent_time is None:
            return True
        # Send when fix state changes
        if gps_stats.get("fix") != self.last_gps_fix:
            return True
        # Send periodically (every 10 seconds)
        if datetime.datetime.now() - self.last_gps_sent_time > datetime.timedelta(
            seconds=10
        ):
            return True
        return False

    def loop(self):
        # First check if the notify queue has a message
        if not self.notify_queue.empty():
            message = self.notify_queue.get_nowait()

            match message.get("message"):
                case "beacon sent":
                    # notify the browser that the beacon was sent.
                    LOG.debug("Sending beacon sent to browser")
                    socketio.emit(
                        "gps_beacon_sent",
                        message,
                        namespace="/sendmsg",
                    )
                case "gps_settings":
                    # update the browser with the GPS settings.
                    LOG.debug("Sending GPS settings to browser")
                    socketio.emit(
                        "gps_settings",
                        message,
                        namespace="/sendmsg",
                    )
                case _:
                    self.notify_queue.put(message)

        if _is_gps_extension_active():
            # Check every 2 seconds to see if we have a fix.
            if self.loop_count % 2 == 0:
                if GPSStats:
                    gps_stats = GPSStats().stats(serializable=True)
                    # When we have no GPS fix, fall back to config lat/lon
                    # so the UI can still show usable coordinates.
                    if not gps_stats.get("fix"):
                        config_lat = _get_latitude()
                        config_lon = _get_longitude()
                        if config_lat and config_lon:
                            gps_stats["latitude"] = config_lat
                            gps_stats["longitude"] = config_lon
                            gps_stats["config_fallback"] = True
                    if self._should_send_gps_stats(gps_stats):
                        self.last_gps_fix = gps_stats.get("fix")
                        # Ensure time field is serializable (str, not datetime)
                        if hasattr(gps_stats.get("time"), "isoformat"):
                            gps_stats["time"] = str(gps_stats["time"])
                        LOG.debug(f"Sending GPS stats to browser: {gps_stats}")
                        self.last_gps_sent_time = datetime.datetime.now()
                        try:
                            socketio.emit(
                                "gps_stats",
                                gps_stats,
                                namespace="/sendmsg",
                            )
                        except TypeError as e:
                            LOG.error(f"Error serializing GPS stats for browser: {e}")
        else:
            if self.loop_count % 60 == 0:
                gps_stats = {
                    "fix": False,
                    "latitude": _get_latitude(),
                    "longitude": _get_longitude(),
                    "altitude": 0,
                    "speed": 0,
                    "track": 0,
                }
                socketio.emit(
                    "gps_stats",
                    gps_stats,
                    namespace="/sendmsg",
                )

        time.sleep(1)
        return True


def _get_transport(stats):
    if CONF.aprs_network.enabled:
        transport = "aprs-is"
        aprs_connection = "<a href='http://status.aprs2.net' >{}</a>".format(
            stats["APRSClientStats"]["server_string"]
        )
    elif CONF.kiss_tcp.enabled:
        transport = "kiss_tcp"
        aprs_connection = "TCPKISS://{}:{}".format(
            CONF.kiss_tcp.host,
            CONF.kiss_tcp.port,
        )
    elif CONF.kiss_serial.enabled:
        transport = "kiss_serial"
        # for pep8 violation
        aprs_connection = (
            "SerialKISS://{}@{} baud".format(
                CONF.kiss_serial.device,
                CONF.kiss_serial.baudrate,
            ),
        )
    elif CONF.fake_client.enabled:
        transport = client.TRANSPORT_FAKE
        aprs_connection = "Fake Client"

    return transport, aprs_connection


def _get_default_path():
    """Get the default path based on the configured transport."""
    if CONF.kiss_tcp.enabled:
        path = CONF.kiss_tcp.path
    elif CONF.kiss_serial.enabled:
        path = CONF.kiss_serial.path
    else:
        # For aprs-is or fake client, no default path
        path = []

    # Convert list to comma-separated string for display
    if isinstance(path, list):
        return ",".join(path) if path else ""
    return path if path else ""


def _get_latitude():
    """Get latitude from the [DEFAULT] section of the APRSD config."""
    try:
        if CONF.latitude:
            return float(CONF.latitude)
    except (cfg.NoSuchOptError, AttributeError, TypeError, ValueError):
        pass
    return 0.0


def _get_longitude():
    """Get longitude from the [DEFAULT] section of the APRSD config."""
    try:
        if CONF.longitude:
            return float(CONF.longitude)
    except (cfg.NoSuchOptError, AttributeError, TypeError, ValueError):
        pass
    return 0.0


@flask_app.route("/location/<callsign>", methods=["POST"])
def location(callsign):
    LOG.debug(f"Fetch location for callsign {callsign}")
    if callsign not in callsign_no_track:
        populate_callsign_location(callsign)
    return flask.Response("", status=204)


@auth.login_required
@flask_app.route("/")
def index():
    stats = _stats()

    # For development
    html_template = "index.html"
    transport, aprs_connection = _get_transport(stats["stats"])

    stats["transport"] = transport
    stats["aprs_connection"] = aprs_connection
    # Get lat/long from extension config, falling back to [DEFAULT] section
    latitude = _get_latitude()
    longitude = _get_longitude()

    # since we just hit the index page, we need to fetch
    # the gps settings from the LocationProcessingThread.
    notify_queue.put({"message": "get_gps_settings"})

    # Get the default path based on the configured transport
    default_path = _get_default_path()

    return flask.render_template(
        html_template,
        initial_stats=stats,
        aprs_connection=aprs_connection,
        callsign=CONF.callsign,
        version=aprsd_webchat_extension.__version__,
        aprsd_version=aprsd.__version__,
        latitude=latitude,
        longitude=longitude,
        is_digipi=CONF.is_digipi,
        beaconing_enabled=CONF.enable_beacon,
        default_path=default_path,
        aprsthursday_enabled=CONF.aprsd_webchat_extension.enable_aprsthursday,
    )


@auth.login_required
@flask_app.route("/send-message-status")
def send_message_status():
    msgs = SentMessages()
    info = msgs.get_all()
    return json.dumps(info)


def _stats():
    now = datetime.datetime.now()

    time_format = "%m-%d-%Y %H:%M:%S"
    stats_dict = stats.stats_collector.collect(serializable=True)
    # Webchat doesnt need these
    if "WatchList" in stats_dict:
        del stats_dict["WatchList"]
    if "SeenList" in stats_dict:
        del stats_dict["SeenList"]
    if "APRSDThreadList" in stats_dict:
        del stats_dict["APRSDThreadList"]
    if "PacketList" in stats_dict:
        del stats_dict["PacketList"]
    if "EmailStats" in stats_dict:
        del stats_dict["EmailStats"]
    if "PluginManager" in stats_dict:
        del stats_dict["PluginManager"]

    # the webchat UI needs to know if we are running on a Digipi.
    # digipi wants ui elements to be disabled.
    stats_dict["is_digipi"] = CONF.is_digipi

    if not _is_gps_extension_active():
        stats_dict["GPSStats"] = {
            "latitude": 0.0,
            "longitude": 0.0,
            "altitude": 0,
            "speed": 0,
            "track": 0,
        }
    elif "GPSStats" not in stats_dict:
        stats_dict["GPSStats"] = {
            "latitude": 0.0,
            "longitude": 0.0,
            "altitude": 0,
            "speed": 0,
            "track": 0,
        }

    # When GPS extension is active but has no fix, inject config
    # coordinates so the UI can show usable position data.
    if _is_gps_extension_active() and not stats_dict["GPSStats"].get("fix"):
        config_lat = _get_latitude()
        config_lon = _get_longitude()
        if config_lat and config_lon:
            stats_dict["GPSStats"]["latitude"] = config_lat
            stats_dict["GPSStats"]["longitude"] = config_lon
            stats_dict["GPSStats"]["config_fallback"] = True

    stats_dict["gps"] = {
        "beaconing_enabled": CONF.enable_beacon,
        "latitude": _get_latitude(),
        "longitude": _get_longitude(),
        "beacon_interval": CONF.beacon_interval,
        "gps_extension": {
            "is_installed": _is_aprsd_gps_extension_installed(),
            "enabled": False,
            "gpsd_host": None,
            "gpsd_port": None,
            "polling_period": None,
            "beacon_type": None,
            "smart_beacon_distance_threshold": None,
            "smart_beacon_time_window": None,
        },
    }

    if _is_aprsd_gps_extension_installed():
        stats_dict["gps"]["gps_extension"] = {
            "is_installed": True,
            "enabled": CONF.aprsd_gps_extension.enabled,
            "gpsd_host": CONF.aprsd_gps_extension.gpsd_host,
            "gpsd_port": CONF.aprsd_gps_extension.gpsd_port,
            "beacon_type": CONF.aprsd_gps_extension.beacon_type,
            "smart_beacon_distance_threshold": CONF.aprsd_gps_extension.smart_beacon_distance_threshold,
            "smart_beacon_time_window": CONF.aprsd_gps_extension.smart_beacon_time_window,
        }

    # Get Location button is enabled when gps extension (installed & enabled) OR lat/lon set
    stats_dict["gps"]["get_location_available"] = (
        _is_aprsd_gps_extension_installed() and CONF.aprsd_gps_extension.enabled
    ) or (bool(_get_latitude()) and bool(_get_longitude()))

    result = {
        "time": now.strftime(time_format),
        "stats": stats_dict,
    }
    return result


@flask_app.route("/stats")
def get_stats():
    stats = _stats()
    transport, aprs_connection = _get_transport(stats["stats"])
    stats["transport"] = transport
    stats["aprs_connection"] = aprs_connection
    return json.dumps(stats)


class SendMessageNamespace(Namespace):
    """Class to handle the socketio interactions."""

    got_ack = False
    reply_sent = False
    msg = None
    request = None

    def __init__(self, namespace=None, config=None):
        super().__init__(namespace)

    def on_connect(self):
        global socketio
        LOG.debug("Web socket connected")
        socketio.emit(
            "connected",
            {"data": "/sendmsg Connected"},
            namespace="/sendmsg",
        )

    def on_disconnect(self):
        LOG.debug("WS Disconnected")

    def on_send(self, data):
        global socketio
        LOG.debug(f"WS: on_send {data}")
        self.request = data
        data["from"] = CONF.callsign
        path = data.get("path", None)
        if not path:
            path = []
        elif "," in path:
            path_opts = path.split(",")
            path = [x.strip() for x in path_opts]
        else:
            path = [path]

        pkt = packets.MessagePacket(
            from_call=data["from"],
            to_call=data["to"].upper(),
            message_text=data["message"],
            path=path,
        )
        pkt.prepare()
        self.msg = pkt
        msgs = SentMessages()
        tx.send(pkt)
        msgs.add(pkt)
        msgs.set_status(pkt.msgNo, "Sending")
        obj = msgs.get(pkt.msgNo)
        socketio.emit(
            "sent",
            obj,
            namespace="/sendmsg",
        )

    def on_aprsthursday_send(self, data):
        """Handle APRSThursday actions from WebSocket client.

        Args:
            data: Dictionary with keys:
                - action: 'join', 'silent_subscribe', 'unsubscribe', or 'message'
                - message: Optional message text
                - mode: 'broadcast' or 'logonly'
        """
        if not CONF.aprsd_webchat_extension.enable_aprsthursday:
            LOG.warning("APRSThursday feature is disabled, ignoring request")
            return

        global socketio
        LOG.debug(f"WS: on_aprsthursday_send {data}")
        action = data.get("action", "")
        message = data.get("message", "")
        mode = data.get("mode", "broadcast")
        path = data.get("path", None)

        if not path:
            path = []
        elif "," in path:
            path_opts = path.split(",")
            path = [x.strip() for x in path_opts]
        else:
            path = [path]

        # Determine destination and message text based on action and mode
        if action == "join" or action == "message":
            if mode == "logonly":
                to_call = "APRSPH"
                msg_text = f"HOTG {message}" if message else "HOTG"
            else:
                to_call = "ANSRVR"
                msg_text = f"CQ HOTG {message}" if message else "CQ HOTG"
        elif action == "silent_subscribe":
            to_call = "ANSRVR"
            msg_text = "K HOTG"
        elif action == "unsubscribe":
            to_call = "ANSRVR"
            msg_text = "U HOTG"
        else:
            LOG.warning(f"Unknown APRSThursday action: {action}")
            return

        pkt = packets.MessagePacket(
            from_call=CONF.callsign,
            to_call=to_call,
            message_text=msg_text,
            path=path,
        )
        pkt.prepare()
        tx.send(pkt)

        msgs = SentMessages()
        msgs.add(pkt)
        msgs.set_status(pkt.msgNo, "Sending")
        obj = msgs.get(pkt.msgNo)
        socketio.emit(
            "sent",
            obj,
            namespace="/sendmsg",
        )

    def on_gps(self, data: dict) -> None:
        """Handle GPS beacon request from WebSocket client.

        Args:
            data: Dictionary containing latitude, longitude, optional path and symbol
        """
        LOG.debug(f"WS on_GPS: {data}")
        lat = float(data["latitude"])
        long = float(data["longitude"])
        LOG.debug(f"Lat {lat}")
        LOG.debug(f"Long {long}")
        path = data.get("path", None)
        if not path:
            path = []
        elif "," in path:
            path_opts = path.split(",")
            path = [x.strip() for x in path_opts]
        else:
            path = [path]

        # Parse symbol (default to car '/>')
        # Validate that symbol is a string and has valid format
        symbol_raw = data.get("symbol", "/>")
        symbol_str = symbol_raw if isinstance(symbol_raw, str) else "/>"
        if (
            len(symbol_str) >= 2
            and symbol_str[0] in ("/", "\\")
            and 33 <= ord(symbol_str[1]) <= 126
        ):
            symbol_table = symbol_str[0]
            symbol_code = symbol_str[1]
        else:
            symbol_table = "/"
            symbol_code = ">"
        # Normalize symbol_str for emit response
        symbol_str = f"{symbol_table}{symbol_code}"
        LOG.debug(f"Symbol: {symbol_str}")

        beacon_pkt = packets.BeaconPacket(
            from_call=CONF.callsign,
            to_call="APDW16",
            latitude=lat,
            longitude=long,
            symbol=symbol_code,
            symbol_table=symbol_table,
            comment="APRSD WebChat Beacon",
            path=path,
        )
        # Only send once — beacons are never acked, so retries just flood RF
        beacon_pkt.retry_count = 1
        tx.send(beacon_pkt, direct=True)
        # Now let the browser know that the beacon was sent.
        socketio.emit(
            "gps_beacon_sent",
            {
                "message": "beacon sent",
                "latitude": lat,
                "longitude": long,
                "symbol": symbol_str,
            },
            namespace="/sendmsg",
        )

    def on_set_beaconing_setting(self, data):
        global notify_queue
        LOG.debug(f"WS on_set_beaconing_setting {data}")
        beacon_type_raw = data.get("beacon_type", 0)
        lookup = {
            0: "none",
            1: "none",
            2: "interval",
            3: "smart",
        }
        beacon_type = lookup.get(int(beacon_type_raw), "none")
        beacon_interval = int(
            data.get(
                "beacon_interval",
                CONF.aprsd_webchat_extension.beacon_interval,
            )
        )
        smart_beacon_distance_threshold = (
            0
            if not data.get("smart_beacon_distance_threshold")
            else data.get("smart_beacon_distance_threshold", 0)
        )
        smart_beacon_time_window = (
            0
            if not data.get("smart_beacon_time_window")
            else data.get("smart_beacon_time_window", 0)
        )
        # Now we have to restart the GPSBeaconThread
        notify_queue.put(
            {
                "message": "beaconing_settings_changed",
                "beacon_type": beacon_type,
                "beacon_interval": int(beacon_interval),
                "smart_beacon_distance_threshold": int(smart_beacon_distance_threshold),
                "smart_beacon_time_window": int(smart_beacon_time_window),
            }
        )

    def handle_message(self, data):
        LOG.debug(f"WS Data {data}")

    def handle_json(self, data):
        LOG.debug(f"WS json {data}")

    def on_get_callsign_location(self, data):
        LOG.debug(f"on_callsign_location {data}")
        if data["callsign"] not in callsign_no_track:
            populate_callsign_location(data["callsign"])


def _derive_allowed_origins(host: str, port: int) -> list:
    """Build the list of Origins Flask-SocketIO will accept for WebSocket upgrades.

    Three layers of configuration, applied in priority order:

    1. ``allowed_origins`` config option — non-empty list completely replaces
       auto-detection. Use when neither auto-detect nor ``public_url`` fits.

    2. ``public_url`` config option — a single public-facing URL added on top of
       the auto-detected set. Needed when a reverse proxy (nginx/caddy) fronts
       Flask and the browser Origin does not match any local interface address.
       Example: ``https://mycall.aprsradio.online`` (aprsradio.online hosted
       service).

    3. Auto-detection — derives origins from the host's local network interfaces.
       Covers direct LAN access by IP, mDNS ``.local`` names, and localhost.
       Sufficient for DigiPi and other embedded deployments where the browser
       reaches Flask directly without a proxy.
    """
    # Layer 1 — explicit full override; the user owns the whole list
    override = CONF.aprsd_webchat_extension.allowed_origins
    if override:
        LOG.info(f"SocketIO CORS: using explicit allowed_origins list: {override}")
        return list(override)

    origins = set()

    # Layer 3 — auto-detect local interface origins
    # When bound to a specific non-wildcard IP, include it directly.
    if host not in ("0.0.0.0", "::", ""):
        origins.add(f"http://{host}:{port}")

    # Resolve the machine's own hostname → IP and add both the short name,
    # the .local mDNS name, and the IP.  Covers raspberrypi / raspberrypi.local
    # as well as any explicit IP the Pi has been assigned.
    try:
        hostname = socket.gethostname()
        local_ip = socket.gethostbyname(hostname)
        origins.add(f"http://{local_ip}:{port}")
        origins.add(f"http://{hostname}:{port}")
        origins.add(f"http://{hostname}.local:{port}")
    except OSError as exc:
        LOG.debug(f"SocketIO CORS: could not resolve local hostname: {exc}")

    # Always allow localhost — covers dev machines and SSH port-forwarding.
    origins.add(f"http://localhost:{port}")
    origins.add(f"http://127.0.0.1:{port}")

    # Layer 2 — public_url adds one more origin on top of auto-detect.
    # Needed for hosted services (aprsradio.online) where the browser Origin
    # is the public hostname, not the Flask bind address.
    public_url = CONF.aprsd_webchat_extension.public_url
    if public_url:
        parsed = urlparse(public_url)
        if parsed.scheme and parsed.netloc:
            public_origin = f"{parsed.scheme}://{parsed.netloc}"
            origins.add(public_origin)
            LOG.info(f"SocketIO CORS: adding public_url origin: {public_origin}")
        else:
            LOG.warning(
                f"SocketIO CORS: public_url '{public_url}' could not be parsed "
                "as a URL — ignoring. Expected format: https://host[:port]"
            )

    result = sorted(origins)
    LOG.info(f"SocketIO CORS allowed origins: {result}")
    return result


def init_flask(loglevel, quiet, port=None):
    """Create the Flask-SocketIO app and return the SocketIO instance.

    Args:
        loglevel: Logging level for the flask/socketio server.
        quiet: Suppress flask/socketio request logging when True.
        port: The port the web server will listen on. Used to derive the
            CORS allowed origins so the browser origin matches the actual
            listen port. Defaults to ``aprsd_webchat_extension.web_port``.
    """
    global socketio, flask_app

    if port is None:
        port = CONF.aprsd_webchat_extension.web_port
    allowed_origins = _derive_allowed_origins(
        CONF.aprsd_webchat_extension.web_ip,
        port,
    )
    socketio = SocketIO(
        flask_app,
        logger=False,
        engineio_logger=False,
        async_mode="eventlet",
        manage_session=False,  # Avoid Flask 3.x AttributeError: session has no setter
        cors_allowed_origins=allowed_origins,
    )

    socketio.on_namespace(
        SendMessageNamespace(
            "/sendmsg",
        ),
    )
    return socketio


# main() ###
@cli.command()
@cli_helper.add_options(cli_helper.common_options)
@click.option(
    "-f",
    "--flush",
    "flush",
    is_flag=True,
    show_default=True,
    default=False,
    help="Flush out all old aged messages on disk.",
)
@click.option(
    "-p",
    "--port",
    "port",
    show_default=True,
    default=None,
    help="Port to listen to web requests.  This overrides the "
    "config.aprsd_webchat_extension.web_port setting.",
)
@click.pass_context
@cli_helper.process_standard_options
def webchat(ctx, flush, port):
    """Web based HAM Radio chat program!"""
    global notify_queue
    loglevel = ctx.obj["loglevel"]
    quiet = ctx.obj["quiet"]

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # setup webchat logging settings.
    webchat_utils.setup_logging(loglevel=loglevel)

    if not _is_extension_enabled():
        LOG.info(
            "aprsd-webchat-extension is disabled "
            "([aprsd_webchat_extension] enabled = false); exiting.",
        )
        return

    LOG.info(f"Python version: {sys.version}")
    LOG.info(f"APRSD Started version: {aprsd.__version__}")
    level, msg = utils._check_version()
    if level:
        LOG.warning(msg)
    else:
        LOG.info(msg)
    utils.package.log_installed_extensions_and_plugins()

    CONF.log_opt_values(logging.getLogger(), logging.DEBUG)
    if not port:
        port = CONF.aprsd_webchat_extension.web_port

    service_threads = service.ServiceThreads()

    # Make sure we have 1 client transport enabled
    if not APRSDClient().is_enabled:
        LOG.error("No Clients are enabled in config.")
        sys.exit(-1)

    if not APRSDClient().is_configured:
        LOG.error("APRS client is not properly configured in config file.")
        sys.exit(-1)

    # Creates the client object
    LOG.info("Creating client connection")
    aprs_client = APRSDClient()
    LOG.info(aprs_client)
    if not aprs_client.login_success:
        # We failed to login, will just quit!
        msg = f"Login Failure: {aprs_client.login_failure}"
        LOG.error(msg)
        print(msg)
        sys.exit(-1)

    service_threads.register(keepalive.KeepAliveThread())
    service_threads.register(stats_thread.APRSDStatsStoreThread())

    socketio = init_flask(loglevel, quiet, port=port)
    service_threads.register(
        rx.APRSDRXThread(
            packet_queue=threads.packet_queue,
        )
    )
    service_threads.register(
        WebChatProcessPacketThread(
            packet_queue=threads.packet_queue,
            socketio=socketio,
        )
    )

    # See if the aprsd-gps-extension is installed and enabled
    if _is_gps_extension_active():
        LOG.info(
            "aprsd-gps-extension is installed and enabled.  Starting GPSBeaconThread."
        )
        from aprsd_gps_extension.threads import GPSBeaconThread

        service_threads.register(GPSBeaconThread.GPSBeaconThread(notify_queue))
        service_threads.register(LocationProcessingThread(notify_queue))
    else:
        # GPS extension is either not installed, or installed but disabled.
        # Use the built in beaconing thread.
        if CONF.enable_beacon:
            if _is_aprsd_gps_extension_installed():
                LOG.info(
                    "aprsd-gps-extension is installed but disabled.  "
                    "Starting built-in Beacon thread.",
                )
            else:
                LOG.info("Beacon Enabled.  Starting built-in Beacon thread.")
            service_threads.register(NonGPSExtensionBeaconThread(notify_queue))
            service_threads.register(LocationProcessingThread(notify_queue))

    service_threads.start()
    # So we can monitor all packets that are TX/RX for the UI.
    packets_collector.PacketCollector().register(WebChatPacketMonitor)
    LOG.info("Start socketio.run()")
    socketio.run(
        flask_app,
        # This is broken for now after removing cryptography
        # and pyopenssl
        # ssl_context="adhoc",
        host=CONF.aprsd_webchat_extension.web_ip,
        port=port,
    )
    service_threads.join()

    LOG.info("WebChat exiting!!!!  Bye.")
