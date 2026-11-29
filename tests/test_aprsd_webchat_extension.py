import json
import os
import tempfile
import typing as t
import unittest
from unittest import mock

import flask
import flask_socketio
from aprsd import conf  # noqa: F401
from aprsd.main import cli
from aprsd.packets import core
from click.testing import CliRunner
from oslo_config import cfg

from aprsd_webchat_extension.cmds import webchat
from aprsd_webchat_extension.conf import main as conf_main

from . import fake

CONF = cfg.CONF
F = t.TypeVar("F", bound=t.Callable[..., t.Any])


class TestDeriveAllowedOrigins(unittest.TestCase):
    """Tests for _derive_allowed_origins() — issue #15.

    All three deployment scenarios are covered:
      - DigiPi / direct LAN (auto-detect, no config)
      - aprsradio.online (public_url set, reverse proxy)
      - Power user (allowed_origins explicit override)
    """

    def setUp(self):
        # Reset config options between tests
        CONF.set_override("public_url", "", group="aprsd_webchat_extension")
        CONF.set_override("allowed_origins", [], group="aprsd_webchat_extension")

    # ------------------------------------------------------------------
    # Layer 1 — explicit allowed_origins override
    # ------------------------------------------------------------------

    def test_explicit_allowed_origins_returns_exact_list(self):
        """When allowed_origins is set it is returned verbatim."""
        explicit = ["http://10.0.0.5:8001", "https://custom.example.com"]
        CONF.set_override("allowed_origins", explicit, group="aprsd_webchat_extension")
        result = webchat._derive_allowed_origins("0.0.0.0", 8001)
        self.assertEqual(sorted(result), sorted(explicit))

    def test_explicit_allowed_origins_skips_auto_detect(self):
        """allowed_origins overrides auto-detection entirely — no extra entries."""
        explicit = ["http://10.0.0.5:8001"]
        CONF.set_override("allowed_origins", explicit, group="aprsd_webchat_extension")
        result = webchat._derive_allowed_origins("0.0.0.0", 8001)
        self.assertEqual(result, explicit)

    def test_explicit_allowed_origins_skips_public_url(self):
        """allowed_origins takes full precedence — public_url is ignored."""
        explicit = ["http://10.0.0.5:8001"]
        CONF.set_override("allowed_origins", explicit, group="aprsd_webchat_extension")
        CONF.set_override(
            "public_url",
            "https://mycall.aprsradio.online",
            group="aprsd_webchat_extension",
        )
        result = webchat._derive_allowed_origins("0.0.0.0", 8001)
        self.assertEqual(result, explicit)
        self.assertNotIn("https://mycall.aprsradio.online", result)

    # ------------------------------------------------------------------
    # Layer 2 — public_url (aprsradio.online / reverse proxy)
    # ------------------------------------------------------------------

    def test_public_url_origin_included_in_result(self):
        """public_url scheme+host is included alongside auto-detected origins."""
        CONF.set_override(
            "public_url",
            "https://mycall.aprsradio.online",
            group="aprsd_webchat_extension",
        )
        result = webchat._derive_allowed_origins("0.0.0.0", 8001)
        self.assertIn("https://mycall.aprsradio.online", result)

    def test_public_url_path_is_stripped(self):
        """Only the scheme+host portion of public_url is used — path is ignored."""
        CONF.set_override(
            "public_url",
            "https://mycall.aprsradio.online/webchat/",
            group="aprsd_webchat_extension",
        )
        result = webchat._derive_allowed_origins("0.0.0.0", 8001)
        self.assertIn("https://mycall.aprsradio.online", result)
        self.assertNotIn("https://mycall.aprsradio.online/webchat/", result)

    def test_public_url_with_port_included(self):
        """public_url with an explicit port is handled correctly."""
        CONF.set_override(
            "public_url",
            "https://mycall.aprsradio.online:9443",
            group="aprsd_webchat_extension",
        )
        result = webchat._derive_allowed_origins("0.0.0.0", 8001)
        self.assertIn("https://mycall.aprsradio.online:9443", result)

    def test_invalid_public_url_is_ignored(self):
        """A malformed public_url does not crash and is simply omitted."""
        CONF.set_override("public_url", "not-a-url", group="aprsd_webchat_extension")
        # Should not raise; auto-detected origins are still returned
        result = webchat._derive_allowed_origins("0.0.0.0", 8001)
        self.assertIsInstance(result, list)
        self.assertNotIn("not-a-url", result)

    # ------------------------------------------------------------------
    # Layer 3 — auto-detection (DigiPi / direct LAN)
    # ------------------------------------------------------------------

    def test_localhost_always_included(self):
        """http://localhost:<port> is always in the auto-detected set."""
        result = webchat._derive_allowed_origins("0.0.0.0", 8001)
        self.assertIn("http://localhost:8001", result)

    def test_loopback_ip_always_included(self):
        """http://127.0.0.1:<port> is always in the auto-detected set."""
        result = webchat._derive_allowed_origins("0.0.0.0", 8001)
        self.assertIn("http://127.0.0.1:8001", result)

    def test_specific_bind_ip_included(self):
        """When bound to a specific IP (not 0.0.0.0) that IP origin is included."""
        result = webchat._derive_allowed_origins("192.168.1.42", 8001)
        self.assertIn("http://192.168.1.42:8001", result)

    def test_wildcard_bind_does_not_add_0000_origin(self):
        """Binding to 0.0.0.0 must not produce an http://0.0.0.0:port origin."""
        result = webchat._derive_allowed_origins("0.0.0.0", 8001)
        self.assertNotIn("http://0.0.0.0:8001", result)

    def test_port_respected_in_all_origins(self):
        """All auto-detected origins use the supplied port number."""
        result = webchat._derive_allowed_origins("0.0.0.0", 9000)
        for origin in result:
            # Every auto-detect origin must end with :9000
            self.assertTrue(
                origin.endswith(":9000"),
                f"Expected origin to use port 9000: {origin}",
            )

    @mock.patch("aprsd_webchat_extension.cmds.webchat.socket.gethostname")
    @mock.patch("aprsd_webchat_extension.cmds.webchat.socket.gethostbyname")
    def test_digipi_lan_ip_included(self, mock_byname, mock_hostname):
        """DigiPi scenario: hostname resolves to a LAN IP → origin included."""
        mock_hostname.return_value = "raspberrypi"
        mock_byname.return_value = "192.168.1.55"
        result = webchat._derive_allowed_origins("0.0.0.0", 8001)
        self.assertIn("http://192.168.1.55:8001", result)
        self.assertIn("http://raspberrypi:8001", result)
        self.assertIn("http://raspberrypi.local:8001", result)

    @mock.patch("aprsd_webchat_extension.cmds.webchat.socket.gethostname")
    @mock.patch("aprsd_webchat_extension.cmds.webchat.socket.gethostbyname")
    def test_hostname_resolution_failure_does_not_crash(
        self, mock_byname, mock_hostname
    ):
        """OSError during hostname resolution is silently logged, not raised."""
        mock_hostname.return_value = "raspberrypi"
        mock_byname.side_effect = OSError("Name or service not known")
        # Should not raise; localhost origins are still returned
        result = webchat._derive_allowed_origins("0.0.0.0", 8001)
        self.assertIn("http://localhost:8001", result)

    @mock.patch("aprsd_webchat_extension.cmds.webchat.socket.gethostname")
    @mock.patch("aprsd_webchat_extension.cmds.webchat.socket.gethostbyname")
    def test_aprsradio_online_scenario(self, mock_byname, mock_hostname):
        """aprsradio.online: public_url set, auto-detect still works for localhost."""
        mock_hostname.return_value = "webchat-container-1"
        mock_byname.return_value = "172.17.0.3"
        CONF.set_override(
            "public_url",
            "https://mycall.aprsradio.online",
            group="aprsd_webchat_extension",
        )
        result = webchat._derive_allowed_origins("127.0.0.1", 8001)
        # Public URL origin must be present
        self.assertIn("https://mycall.aprsradio.online", result)
        # Localhost still present for admin/SSH access
        self.assertIn("http://localhost:8001", result)
        self.assertIn("http://127.0.0.1:8001", result)

    def test_returns_list_not_set(self):
        """Return type must be a list (Flask-SocketIO requires a list or string)."""
        result = webchat._derive_allowed_origins("0.0.0.0", 8001)
        self.assertIsInstance(result, list)


class TestLocationEndpoint(unittest.TestCase):
    """Tests for the /location/<callsign> POST endpoint (issue #13)."""

    def setUp(self):
        CONF.callsign = fake.FAKE_TO_CALLSIGN
        CONF.trace_enabled = False
        # Ensure SocketIO is initialised so flask_app is ready for test client
        webchat.init_flask("DEBUG", False)
        self.client = webchat.flask_app.test_client()

    @mock.patch("aprsd_webchat_extension.cmds.webchat.populate_callsign_location")
    def test_location_returns_204_for_normal_callsign(self, mock_populate):
        """POST /location/<callsign> must return HTTP 204 for a trackable callsign."""
        response = self.client.post("/location/W1AW")
        self.assertEqual(response.status_code, 204)
        mock_populate.assert_called_once_with("W1AW")

    @mock.patch("aprsd_webchat_extension.cmds.webchat.populate_callsign_location")
    def test_location_returns_204_for_no_track_callsign(self, mock_populate):
        """POST /location/<callsign> must return HTTP 204 even for no-track callsigns."""
        # ANSRVR is in callsign_no_track — populate_callsign_location should not be called
        response = self.client.post("/location/ANSRVR")
        self.assertEqual(response.status_code, 204)
        mock_populate.assert_not_called()

    @mock.patch("aprsd_webchat_extension.cmds.webchat.populate_callsign_location")
    def test_location_does_not_track_blocked_callsigns(self, mock_populate):
        """Callsigns in callsign_no_track must not trigger a location lookup."""
        for callsign in webchat.callsign_no_track:
            mock_populate.reset_mock()
            response = self.client.post(f"/location/{callsign}")
            self.assertEqual(
                response.status_code,
                204,
                f"Expected 204 for blocked callsign {callsign}",
            )
            mock_populate.assert_not_called()

    @mock.patch("aprsd_webchat_extension.cmds.webchat.populate_callsign_location")
    def test_location_response_body_is_empty(self, mock_populate):
        """The 204 response body must be empty."""
        response = self.client.post("/location/K1ABC")
        self.assertEqual(response.data, b"")


class TestSendMessageCommand(unittest.TestCase):
    def config_and_init(self, login=None, password=None):
        CONF.callsign = fake.FAKE_TO_CALLSIGN
        CONF.trace_enabled = False
        CONF.watch_list.packet_keep_count = 1
        if login:
            CONF.aprs_network.login = login
        if password:
            CONF.aprs_network.password = password

    @mock.patch("aprsd.log.log.setup_logging")
    def test_init_flask(self, mock_logging):
        """Make sure we get an error if there is no login and config."""

        CliRunner()
        self.config_and_init()

        socketio = webchat.init_flask("DEBUG", False)
        self.assertIsInstance(socketio, flask_socketio.SocketIO)
        self.assertIsInstance(webchat.flask_app, flask.Flask)

    @mock.patch("aprsd_webchat_extension.cmds.webchat._derive_allowed_origins")
    @mock.patch("aprsd.log.log.setup_logging")
    def test_init_flask_uses_effective_port_for_cors_origins(
        self, mock_logging, mock_derive
    ):
        """CORS origins must use the effective listen port, not the config web_port.

        Regression test: `aprsd webchat --port 9999` bound the server to 9999
        but _derive_allowed_origins() was called with the config web_port (8001),
        so the browser at http://localhost:9999 was rejected with
        "is not an accepted origin".
        """
        webchat.init_flask("DEBUG", False, port=9999)
        host, port = mock_derive.call_args.args
        self.assertEqual(port, 9999)

    @mock.patch("aprsd_webchat_extension.cmds.webchat.SentMessages")
    def test_process_ack_packet(
        self,
        mock_sent_messages,
    ):
        self.config_and_init()
        # Create an ACK packet
        packet = fake.fake_ack_packet()
        ack_num = packet.get("msgNo")

        # Mock SentMessages to return a message
        mock_msgs = mock.MagicMock()
        mock_msgs.get.return_value = {"message": "test"}
        mock_sent_messages.return_value = mock_msgs

        mock_queue = mock.MagicMock()
        socketio = mock.MagicMock()
        wcp = webchat.WebChatProcessPacketThread(mock_queue, socketio)

        wcp.process_ack_packet(packet)
        # Verify SentMessages methods were called
        mock_msgs.ack.assert_called_once_with(ack_num)
        mock_msgs.get.assert_called_once_with(ack_num)
        # Verify socketio.emit was called with the correct arguments
        socketio.emit.assert_called_once()
        call_args = socketio.emit.call_args
        assert call_args[0][0] == "ack"
        assert call_args[0][1] == {"message": "test"}
        assert call_args[1]["namespace"] == "/sendmsg"

    @mock.patch("aprsd_webchat_extension.cmds.webchat.APRSDClient")
    @mock.patch("aprsd_webchat_extension.cmds.webchat.populate_callsign_location")
    def test_process_our_message_packet(
        self,
        mock_populate_location,
        mock_client_class,
    ):
        self.config_and_init()
        packet = fake.fake_packet(
            message="blah",
            msg_number=1,
            message_format=core.PACKET_TYPE_MESSAGE,
        )
        # Mock the client with driver.transport attribute
        mock_client = mock.MagicMock()
        mock_driver = mock.MagicMock()
        mock_driver.transport = "aprs-is"
        mock_client.driver = mock_driver
        mock_client_class.return_value = mock_client
        mock_queue = mock.MagicMock()
        socketio = mock.MagicMock()
        wcp = webchat.WebChatProcessPacketThread(mock_queue, socketio)

        wcp.process_our_message_packet(packet)
        # The method should emit the packet to the browser
        socketio.emit.assert_called_once()
        # Check that emit was called with the correct arguments
        call_args = socketio.emit.call_args
        assert call_args[0][0] == "new"
        assert call_args[0][1] == packet.__dict__
        assert call_args[1]["namespace"] == "/sendmsg"


class TestSendMessageNamespace(unittest.TestCase):
    """Tests for WebSocket GPS beacon handling with symbol parameter."""

    def config_and_init(self):
        CONF.callsign = fake.FAKE_TO_CALLSIGN
        CONF.trace_enabled = False

    @mock.patch("aprsd_webchat_extension.cmds.webchat.tx")
    @mock.patch("aprsd_webchat_extension.cmds.webchat.socketio")
    @mock.patch("aprsd_webchat_extension.cmds.webchat.packets")
    def test_on_gps_with_symbol(self, mock_packets, mock_socketio, mock_tx):
        """Test on_gps handler with symbol parameter."""
        self.config_and_init()

        # Create instance of SendMessageNamespace
        namespace = webchat.SendMessageNamespace("/sendmsg")

        # Call on_gps with symbol parameter
        data = {
            "latitude": 37.7749,
            "longitude": -122.4194,
            "path": "WIDE1-1",
            "symbol": "/-",  # House symbol
        }
        namespace.on_gps(data)

        # Verify BeaconPacket was created with correct symbol
        mock_packets.BeaconPacket.assert_called_once()
        call_kwargs = mock_packets.BeaconPacket.call_args[1]
        assert call_kwargs["symbol"] == "-"
        assert call_kwargs["symbol_table"] == "/"
        assert call_kwargs["latitude"] == 37.7749
        assert call_kwargs["longitude"] == -122.4194

        # Verify tx.send was called to transmit the beacon
        mock_tx.send.assert_called_once()

        # Verify socketio.emit was called with symbol in response
        mock_socketio.emit.assert_called_once()
        emit_args = mock_socketio.emit.call_args
        assert emit_args[0][0] == "gps_beacon_sent"
        assert emit_args[0][1]["symbol"] == "/-"

    @mock.patch("aprsd_webchat_extension.cmds.webchat.tx")
    @mock.patch("aprsd_webchat_extension.cmds.webchat.socketio")
    @mock.patch("aprsd_webchat_extension.cmds.webchat.packets")
    def test_on_gps_without_symbol_backward_compatible(
        self, mock_packets, mock_socketio, mock_tx
    ):
        """Test on_gps handler backward compatibility without symbol parameter."""
        self.config_and_init()

        # Create instance of SendMessageNamespace
        namespace = webchat.SendMessageNamespace("/sendmsg")

        # Call on_gps without symbol parameter (old client behavior)
        data = {"latitude": 40.7128, "longitude": -74.0060, "path": "WIDE1-1,WIDE2-1"}
        namespace.on_gps(data)

        # Verify BeaconPacket was created with default car symbol
        mock_packets.BeaconPacket.assert_called_once()
        call_kwargs = mock_packets.BeaconPacket.call_args[1]
        assert call_kwargs["symbol"] == ">"  # Default car symbol code
        assert call_kwargs["symbol_table"] == "/"  # Default primary table

        # Verify tx.send was called to transmit the beacon
        mock_tx.send.assert_called_once()

        # Verify socketio.emit was called with default symbol in response
        mock_socketio.emit.assert_called_once()
        emit_args = mock_socketio.emit.call_args
        assert emit_args[0][0] == "gps_beacon_sent"
        assert emit_args[0][1]["symbol"] == "/>"  # Default car symbol

    @mock.patch("aprsd_webchat_extension.cmds.webchat.tx")
    @mock.patch("aprsd_webchat_extension.cmds.webchat.socketio")
    @mock.patch("aprsd_webchat_extension.cmds.webchat.packets")
    def test_on_gps_with_alternate_table_symbol(
        self, mock_packets, mock_socketio, mock_tx
    ):
        """Test on_gps handler with alternate table symbol."""
        self.config_and_init()

        # Create instance of SendMessageNamespace
        namespace = webchat.SendMessageNamespace("/sendmsg")

        # Call on_gps with alternate table symbol
        data = {
            "latitude": 51.5074,
            "longitude": -0.1278,
            "symbol": "\\>",  # Car with overlay (alternate table)
        }
        namespace.on_gps(data)

        # Verify BeaconPacket was created with alternate table
        mock_packets.BeaconPacket.assert_called_once()
        call_kwargs = mock_packets.BeaconPacket.call_args[1]
        assert call_kwargs["symbol"] == ">"
        assert call_kwargs["symbol_table"] == "\\"

        # Verify tx.send was called to transmit the beacon
        mock_tx.send.assert_called_once()

        # Verify response includes correct symbol
        emit_args = mock_socketio.emit.call_args
        assert emit_args[0][1]["symbol"] == "\\>"


class TestSetupLogging(unittest.TestCase):
    """Tests for setup_logging() — issue #14 (dead code / loglevel not assigned)."""

    def test_loglevel_used_from_conf_when_none(self):
        """When loglevel=None, setup_logging() must use CONF.logging.log_level."""
        from aprsd_webchat_extension import utils as webchat_utils

        # Just verify no AttributeError / TypeError is raised
        try:
            webchat_utils.setup_logging(loglevel=None)
        except Exception as exc:
            self.fail(f"setup_logging(loglevel=None) raised unexpectedly: {exc}")

    def test_loglevel_resolved_from_log_levels_map(self):
        """When a string loglevel is passed it must be resolved via LOG_LEVELS without KeyError."""
        from aprsd_webchat_extension import utils as webchat_utils

        try:
            webchat_utils.setup_logging(loglevel="DEBUG")
        except KeyError as exc:
            self.fail(f"setup_logging('DEBUG') raised KeyError: {exc}")


class TestBuildLocationFromRepeat(unittest.TestCase):
    """Tests for _build_location_from_repeat() — issue #17.

    The function previously logged at WARNING level with raw list objects;
    those are now LOG.debug with f-strings.
    """

    def test_valid_message_parses_correctly(self):
        """A well-formed ^ld^ message is parsed into a dict with expected keys."""
        msg = "^ld^W1AW:37.5,-122.3,100.0,90.0,30.0,1699000000,/>>"
        result = webchat._build_location_from_repeat(msg)
        self.assertIsNotNone(result)
        self.assertEqual(result["callsign"], "W1AW")
        self.assertAlmostEqual(result["lat"], 37.5)
        self.assertAlmostEqual(result["lon"], -122.3)

    def test_malformed_message_returns_none(self):
        """A message that cannot be parsed returns None without raising."""
        result = webchat._build_location_from_repeat("totally_invalid")
        self.assertIsNone(result)

    def test_missing_fields_returns_none(self):
        """Fewer than 6 comma-separated fields → None."""
        msg = "^ld^W1AW:37.5,-122.3"
        result = webchat._build_location_from_repeat(msg)
        self.assertIsNone(result)


class TestIsAprsdGpsExtensionInstalled(unittest.TestCase):
    """Tests for _is_aprsd_gps_extension_installed() — issue #22."""

    def test_returns_false_when_not_installed(self):
        """Returns False when aprsd_gps_extension is not importable."""
        with mock.patch.dict("sys.modules", {"aprsd_gps_extension": None}):
            result = webchat._is_aprsd_gps_extension_installed()
            self.assertFalse(result)

    def test_returns_true_when_installed(self):
        """Returns True when aprsd_gps_extension is importable."""
        fake_module = mock.MagicMock()
        with mock.patch.dict("sys.modules", {"aprsd_gps_extension": fake_module}):
            result = webchat._is_aprsd_gps_extension_installed()
            self.assertTrue(result)


class TestSignalHandler(unittest.TestCase):
    """Tests for signal_handler() — issue #23."""

    @mock.patch("aprsd_webchat_extension.cmds.webchat.stats")
    @mock.patch("aprsd_webchat_extension.cmds.webchat.threads")
    def test_signal_handler_calls_sys_exit(self, mock_threads, mock_stats):
        """signal_handler() must call sys.exit(0) directly."""
        mock_threads.APRSDThreadList.return_value.stop_all = mock.MagicMock()
        mock_stats.stats_collector.stop_all = mock.MagicMock()
        frame = mock.MagicMock()
        frame.__str__ = lambda s: "main"
        with self.assertRaises(SystemExit) as ctx:
            webchat.signal_handler(None, frame)
        self.assertEqual(ctx.exception.code, 0)

    @mock.patch("aprsd_webchat_extension.cmds.webchat.stats")
    @mock.patch("aprsd_webchat_extension.cmds.webchat.threads")
    def test_signal_handler_subprocess_frame_does_not_exit(
        self, mock_threads, mock_stats
    ):
        """When 'subprocess' appears in the frame string, sys.exit is NOT called."""
        mock_threads.APRSDThreadList.return_value.stop_all = mock.MagicMock()
        mock_stats.stats_collector.stop_all = mock.MagicMock()
        frame = mock.MagicMock()
        frame.__str__ = lambda s: "subprocess run"
        webchat.signal_handler(None, frame)  # must return normally

    @mock.patch("aprsd_webchat_extension.cmds.webchat.stats")
    @mock.patch("aprsd_webchat_extension.cmds.webchat.threads")
    def test_signal_handler_disconnects_clients_before_exit(
        self, mock_threads, mock_stats
    ):
        """signal_handler() must close socketio clients nonblocking before exit.

        Regression test: sys.exit(0) inside eventlet's wsgi server blocks until
        all active connections close (eventlet waits for active connections on
        any exception, including SystemExit). engineio socket.close(wait=True)
        also calls queue.join(), which stalls for a polling client with no GET
        in progress. Clients must be closed with wait=False so shutdown is
        prompt.
        """
        mock_threads.APRSDThreadList.return_value.stop_all = mock.MagicMock()
        mock_stats.stats_collector.stop_all = mock.MagicMock()
        fake_socket = mock.MagicMock()
        fake_socket.sid = "abc"
        fake_eio = mock.MagicMock()
        fake_eio.sockets = {"abc": fake_socket}
        fake_server = mock.MagicMock()
        fake_server.eio = fake_eio
        fake_sio = mock.MagicMock()
        fake_sio.server = fake_server
        frame = mock.MagicMock()
        frame.__str__ = lambda s: "main"
        with mock.patch("aprsd_webchat_extension.cmds.webchat.socketio", fake_sio):
            with self.assertRaises(SystemExit):
                webchat.signal_handler(None, frame)
        fake_socket.close.assert_called_once_with(wait=False)
        fake_eio.disconnect.assert_not_called()

    @mock.patch("aprsd_webchat_extension.cmds.webchat.stats")
    @mock.patch("aprsd_webchat_extension.cmds.webchat.threads")
    def test_signal_handler_subprocess_frame_does_not_disconnect(
        self, mock_threads, mock_stats
    ):
        """On the subprocess frame path (no exit), clients must NOT be closed."""
        mock_threads.APRSDThreadList.return_value.stop_all = mock.MagicMock()
        mock_stats.stats_collector.stop_all = mock.MagicMock()
        fake_socket = mock.MagicMock()
        fake_socket.sid = "abc"
        fake_eio = mock.MagicMock()
        fake_eio.sockets = {"abc": fake_socket}
        fake_server = mock.MagicMock()
        fake_server.eio = fake_eio
        fake_sio = mock.MagicMock()
        fake_sio.server = fake_server
        frame = mock.MagicMock()
        frame.__str__ = lambda s: "subprocess run"
        with mock.patch("aprsd_webchat_extension.cmds.webchat.socketio", fake_sio):
            webchat.signal_handler(None, frame)
        fake_socket.close.assert_not_called()


class TestOnSetBeaconingSettingDefensive(unittest.TestCase):
    """Tests for on_set_beaconing_setting() — issue #24."""

    def setUp(self):
        CONF.callsign = fake.FAKE_TO_CALLSIGN
        CONF.trace_enabled = False
        webchat.init_flask("DEBUG", False)
        import queue

        self._orig_queue = webchat.notify_queue
        webchat.notify_queue = queue.Queue()

    def tearDown(self):
        webchat.notify_queue = self._orig_queue

    def test_valid_beacon_type_accepted(self):
        """A valid beacon_type (0-3) must not raise."""
        ns = webchat.SendMessageNamespace("/sendmsg")
        ns.on_set_beaconing_setting({"beacon_type": 2, "beacon_interval": 600})
        item = webchat.notify_queue.get_nowait()
        self.assertEqual(item["beacon_type"], "interval")
        self.assertEqual(item["beacon_interval"], 600)

    def test_out_of_range_beacon_type_defaults_to_none(self):
        """An out-of-range beacon_type must not KeyError — defaults to 'none'."""
        ns = webchat.SendMessageNamespace("/sendmsg")
        ns.on_set_beaconing_setting({"beacon_type": 99, "beacon_interval": 300})
        item = webchat.notify_queue.get_nowait()
        self.assertEqual(item["beacon_type"], "none")

    def test_missing_beacon_type_uses_default(self):
        """Missing 'beacon_type' must not KeyError — defaults to 'none'."""
        ns = webchat.SendMessageNamespace("/sendmsg")
        ns.on_set_beaconing_setting({"beacon_interval": 300})
        item = webchat.notify_queue.get_nowait()
        self.assertEqual(item["beacon_type"], "none")

    def test_missing_beacon_interval_uses_config_default(self):
        """Missing 'beacon_interval' uses CONF.aprsd_webchat_extension.beacon_interval."""
        ns = webchat.SendMessageNamespace("/sendmsg")
        ns.on_set_beaconing_setting({"beacon_type": 0})
        item = webchat.notify_queue.get_nowait()
        self.assertEqual(
            item["beacon_interval"], CONF.aprsd_webchat_extension.beacon_interval
        )


class TestEventletAsyncMode(unittest.TestCase):
    """Tests for issue #16 — eventlet async mode / no allow_unsafe_werkzeug."""

    def config_and_init(self):
        CONF.callsign = fake.FAKE_TO_CALLSIGN
        CONF.trace_enabled = False
        CONF.watch_list.packet_keep_count = 1

    @mock.patch("aprsd.log.log.setup_logging")
    def test_init_flask_uses_eventlet_async_mode(self, mock_logging):
        """init_flask() must configure SocketIO with async_mode='eventlet'."""
        self.config_and_init()
        with mock.patch("aprsd_webchat_extension.cmds.webchat.SocketIO") as mock_sio:
            mock_sio.return_value.on_namespace = mock.MagicMock()
            webchat.init_flask("DEBUG", False)
            _, kwargs = mock_sio.call_args
            self.assertEqual(
                kwargs.get("async_mode"),
                "eventlet",
                "SocketIO must be initialised with async_mode='eventlet'",
            )

    @mock.patch("aprsd.log.log.setup_logging")
    def test_init_flask_does_not_use_threading_async_mode(self, mock_logging):
        """init_flask() must NOT use the single-threaded 'threading' async mode."""
        self.config_and_init()
        with mock.patch("aprsd_webchat_extension.cmds.webchat.SocketIO") as mock_sio:
            mock_sio.return_value.on_namespace = mock.MagicMock()
            webchat.init_flask("DEBUG", False)
            _, kwargs = mock_sio.call_args
            self.assertNotEqual(
                kwargs.get("async_mode"),
                "threading",
                "async_mode='threading' uses the Werkzeug dev server and must not be used",
            )


class TestCallsignLocationsTTLCache(unittest.TestCase):
    """Tests for issue #26 — callsign_locations must be a bounded TTL cache."""

    def test_callsign_locations_is_ttl_cache(self):
        """callsign_locations must be a TTLCache, not a plain dict."""
        from cachetools import TTLCache

        self.assertIsInstance(
            webchat.callsign_locations,
            TTLCache,
            "callsign_locations must be a TTLCache to prevent unbounded memory growth",
        )

    def test_callsign_locations_has_maxsize(self):
        """TTLCache maxsize must be set to a positive integer."""
        self.assertGreater(
            webchat.callsign_locations.maxsize,
            0,
            "TTLCache maxsize must be > 0",
        )

    def test_callsign_locations_has_ttl(self):
        """TTLCache ttl must be set (entries must expire)."""
        self.assertGreater(
            webchat.callsign_locations.ttl,
            0,
            "TTLCache ttl must be > 0 so stale entries are evicted",
        )

    def test_callsign_locations_respects_maxsize(self):
        """Inserting more entries than maxsize must evict the oldest ones."""
        from cachetools import TTLCache

        small_cache: TTLCache = TTLCache(maxsize=3, ttl=86400)
        for i in range(5):
            small_cache[f"CALL{i}"] = {"lat": float(i), "lon": float(i)}
        # Cache should never exceed maxsize
        self.assertLessEqual(len(small_cache), 3)


class TestIsHotgMessage(unittest.TestCase):
    """Tests for is_hotg_message() — issue #25."""

    def test_traditional_ansrvr_relay_is_hotg(self):
        """ANSRVR source with colon in message is a HOTG relay."""
        self.assertTrue(webchat.is_hotg_message("ANSRVR", "W1AW: hello thursday"))

    def test_notification_format_n_hotg_space(self):
        """N:HOTG<space> prefix is a HOTG notification regardless of source."""
        self.assertTrue(webchat.is_hotg_message("W2XYZ", "N:HOTG hello world"))

    def test_notification_format_n_hotg_colon(self):
        """N:HOTG: prefix is also a valid HOTG notification."""
        self.assertTrue(webchat.is_hotg_message("K3ABC", "N:HOTG:hello world"))

    def test_non_ansrvr_source_no_prefix_not_hotg(self):
        """Regular message from non-ANSRVR source is not HOTG."""
        self.assertFalse(webchat.is_hotg_message("W1AW", "hello there"))

    def test_empty_message_not_hotg(self):
        """Empty message is not HOTG."""
        self.assertFalse(webchat.is_hotg_message("ANSRVR", ""))

    def test_none_message_not_hotg(self):
        """None message is not HOTG."""
        self.assertFalse(webchat.is_hotg_message("ANSRVR", None))

    def test_case_insensitive_from_call(self):
        """ANSRVR source check is case-insensitive."""
        self.assertTrue(webchat.is_hotg_message("ansrvr", "W1AW: message"))

    def test_n_hotg_case_insensitive(self):
        """N:HOTG prefix check is case-insensitive."""
        self.assertTrue(webchat.is_hotg_message("W1AW", "n:hotg hello"))


class TestParseHotgMessage(unittest.TestCase):
    """Tests for parse_hotg_message() — issue #25."""

    def test_traditional_format_returns_sender_and_message(self):
        """Traditional ANSRVR relay parses callsign and message."""
        result = webchat.parse_hotg_message("ANSRVR", "W1AW: hello thursday")
        self.assertIsNotNone(result)
        self.assertEqual(result["sender"], "W1AW")
        self.assertEqual(result["message"], "hello thursday")

    def test_notification_n_hotg_space_format(self):
        """N:HOTG<space> notification uses from_call as sender."""
        result = webchat.parse_hotg_message("K5XYZ", "N:HOTG hello world")
        self.assertIsNotNone(result)
        self.assertEqual(result["sender"], "K5XYZ")
        self.assertEqual(result["message"], "hello world")

    def test_notification_n_hotg_colon_format(self):
        """N:HOTG: notification uses from_call as sender."""
        result = webchat.parse_hotg_message("W9ABC", "N:HOTG:the message")
        self.assertIsNotNone(result)
        self.assertEqual(result["sender"], "W9ABC")
        self.assertEqual(result["message"], "the message")

    def test_none_message_returns_none(self):
        """None message text returns None."""
        self.assertIsNone(webchat.parse_hotg_message("ANSRVR", None))

    def test_empty_message_returns_none(self):
        """Empty message text returns None."""
        self.assertIsNone(webchat.parse_hotg_message("ANSRVR", ""))

    def test_n_hotg_with_empty_content_returns_none(self):
        """N:HOTG with empty payload returns None."""
        self.assertIsNone(webchat.parse_hotg_message("W1AW", "N:HOTG "))

    def test_sender_uppercased(self):
        """Sender callsign is uppercased regardless of input case."""
        result = webchat.parse_hotg_message("ANSRVR", "w1aw: hello")
        self.assertEqual(result["sender"], "W1AW")


class TestIsAnsvrConfirmation(unittest.TestCase):
    """Tests for is_ansrvr_confirmation() — issue #25."""

    def test_subscribed_keyword_triggers(self):
        """'subscribed' keyword from ANSRVR is a confirmation."""
        self.assertTrue(
            webchat.is_ansrvr_confirmation("ANSRVR", "You have subscribed to HOTG")
        )

    def test_unsubscribed_keyword_triggers(self):
        """'unsubscribed' keyword from ANSRVR is a confirmation."""
        self.assertTrue(
            webchat.is_ansrvr_confirmation("ANSRVR", "unsubscribed from group")
        )

    def test_joined_keyword_triggers(self):
        """'joined' keyword from ANSRVR is a confirmation."""
        self.assertTrue(webchat.is_ansrvr_confirmation("ANSRVR", "You joined HOTG"))

    def test_left_keyword_triggers(self):
        """'left' keyword from ANSRVR is a confirmation."""
        self.assertTrue(webchat.is_ansrvr_confirmation("ANSRVR", "left the group"))

    def test_aprsph_source_triggers(self):
        """APRSPH source also triggers confirmation detection."""
        self.assertTrue(webchat.is_ansrvr_confirmation("APRSPH", "confirmed"))

    def test_non_ansrvr_source_not_confirmation(self):
        """Random callsign with subscription keyword is not a confirmation."""
        self.assertFalse(webchat.is_ansrvr_confirmation("W1AW", "subscribed"))

    def test_empty_from_call_not_confirmation(self):
        """Empty from_call returns False."""
        self.assertFalse(webchat.is_ansrvr_confirmation("", "subscribed"))

    def test_none_message_not_confirmation(self):
        """None message returns False."""
        self.assertFalse(webchat.is_ansrvr_confirmation("ANSRVR", None))

    def test_ansrvr_without_keywords_not_confirmation(self):
        """ANSRVR message without confirmation keywords is not a confirmation."""
        self.assertFalse(webchat.is_ansrvr_confirmation("ANSRVR", "W1AW: hello"))


class TestCalculateLocationData(unittest.TestCase):
    """Tests for _calculate_location_data() — issue #25."""

    def _base_data(self, callsign="W1AW", lat=42.0, lon=-71.0):
        return {
            "callsign": callsign,
            "lat": lat,
            "lon": lon,
            "altitude": 10.0,
            "speed": 0,
            "course": 0,
            "lasttime": 1700000000,
        }

    @mock.patch(
        "aprsd_webchat_extension.cmds.webchat._is_gps_extension_active",
        return_value=False,
    )
    @mock.patch("aprsd_webchat_extension.cmds.webchat._get_latitude", return_value=0.0)
    @mock.patch("aprsd_webchat_extension.cmds.webchat._get_longitude", return_value=0.0)
    def test_returns_expected_keys(self, mock_lon, mock_lat, mock_gps):
        """_calculate_location_data() must return all required keys."""
        result = webchat._calculate_location_data(self._base_data())
        for key in (
            "callsign",
            "lat",
            "lon",
            "altitude",
            "speed",
            "lasttime",
            "course",
            "compass_bearing",
            "timeago",
            "distance",
        ):
            self.assertIn(key, result, f"Missing key: {key}")

    @mock.patch(
        "aprsd_webchat_extension.cmds.webchat._is_gps_extension_active",
        return_value=False,
    )
    @mock.patch("aprsd_webchat_extension.cmds.webchat._get_latitude", return_value=0.0)
    @mock.patch("aprsd_webchat_extension.cmds.webchat._get_longitude", return_value=0.0)
    def test_distance_is_negative_when_no_own_location(
        self, mock_lon, mock_lat, mock_gps
    ):
        """Distance must be -1 when our own lat/lon are both 0.0 (unknown)."""
        result = webchat._calculate_location_data(self._base_data())
        self.assertEqual(result["distance"], "-1.0")

    @mock.patch(
        "aprsd_webchat_extension.cmds.webchat._is_gps_extension_active",
        return_value=False,
    )
    @mock.patch(
        "aprsd_webchat_extension.cmds.webchat._get_latitude", return_value=42.36
    )
    @mock.patch(
        "aprsd_webchat_extension.cmds.webchat._get_longitude", return_value=-71.06
    )
    def test_distance_calculated_when_own_location_known(
        self, mock_lon, mock_lat, mock_gps
    ):
        """Distance must be a non-negative number when own location is known."""
        result = webchat._calculate_location_data(
            self._base_data(lat=42.40, lon=-71.10)
        )
        dist = float(result["distance"])
        self.assertGreaterEqual(dist, 0.0)

    @mock.patch(
        "aprsd_webchat_extension.cmds.webchat._is_gps_extension_active",
        return_value=False,
    )
    @mock.patch("aprsd_webchat_extension.cmds.webchat._get_latitude", return_value=0.0)
    @mock.patch("aprsd_webchat_extension.cmds.webchat._get_longitude", return_value=0.0)
    def test_callsign_preserved_in_result(self, mock_lon, mock_lat, mock_gps):
        """The callsign in input must be preserved in the output."""
        result = webchat._calculate_location_data(self._base_data(callsign="K9TEST"))
        self.assertEqual(result["callsign"], "K9TEST")


class TestEnabledOption(unittest.TestCase):
    """The [aprsd_webchat_extension] enabled option."""

    def test_enabled_option_is_read_from_config_file(self):
        """A real config file with enabled = false must be parsed as False."""
        test_conf = cfg.ConfigOpts()
        conf_main.register_opts(test_conf)
        with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as fh:
            fh.write("[aprsd_webchat_extension]\nenabled = false\n")
            path = fh.name
        self.addCleanup(os.unlink, path)
        test_conf([], project="aprsd", default_config_files=[path])
        self.assertFalse(test_conf.aprsd_webchat_extension.enabled)


class TestWebChatPacketMonitor(unittest.TestCase):
    """The monitor is registered when the webchat command starts."""

    def test_conforms_to_packet_monitor_protocol(self):
        from aprsd.packets.collector import PacketMonitor

        # register() rejects a monitor missing is_enabled() on aprsd 5.1.0.
        self.assertIsInstance(webchat.WebChatPacketMonitor, PacketMonitor)

    def test_is_enabled_always_true_when_registered(self):
        """Registration only happens behind the enabled gate, so rx/tx run."""
        self.assertTrue(webchat.WebChatPacketMonitor().is_enabled())

    def test_tx_emits_json_serializable_payload(self):
        """Beacon packets hold a Position, which cannot be sent as-is."""
        packet = core.BeaconPacket(
            from_call=CONF.callsign,
            to_call="APDW16",
            position=core.Position(latitude=40.236, longitude=-78.827, comment="test"),
        )
        with mock.patch.object(webchat, "socketio", mock.Mock()) as mock_socketio:
            webchat.WebChatPacketMonitor().tx(packet)

        mock_socketio.emit.assert_called_once()
        event, payload = mock_socketio.emit.call_args.args
        self.assertEqual("tx_pkt", event)
        self.assertEqual(
            {"_type": packet._type, "from_call": CONF.callsign, "to_call": "APDW16"},
            payload,
        )
        json.dumps(payload)

    def test_rx_ignores_packets_for_other_callsigns(self):
        packet = core.MessagePacket(
            from_call="K9TEST", to_call="OTHER", message_text="hi"
        )
        with mock.patch.object(webchat, "socketio", mock.Mock()) as mock_socketio:
            webchat.WebChatPacketMonitor().rx(packet)
        mock_socketio.emit.assert_not_called()

    @mock.patch(
        "aprsd_webchat_extension.cmds.webchat._is_extension_enabled",
        return_value=False,
    )
    def test_disabled_extension_exits_before_starting(self, mock_enabled):
        """enabled = false must not start the client, web server or threads."""
        runner = CliRunner()
        with (
            mock.patch(
                "aprsd_webchat_extension.cmds.webchat.APRSDClient"
            ) as client_cls,
            mock.patch(
                "aprsd_webchat_extension.cmds.webchat.service.ServiceThreads"
            ) as service_cls,
            mock.patch("aprsd_webchat_extension.cmds.webchat.init_flask") as init_flask,
            mock.patch(
                "aprsd_webchat_extension.cmds.webchat.webchat_utils.setup_logging"
            ),
        ):
            result = runner.invoke(cli, ["webchat"], catch_exceptions=False)

        self.assertEqual(result.exit_code, 0, result.output)
        mock_enabled.assert_called_once()
        client_cls.assert_not_called()
        service_cls.assert_not_called()
        init_flask.assert_not_called()
