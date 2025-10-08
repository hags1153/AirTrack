import csv
import io
import unittest
from unittest.mock import patch

from scripts import utils


class ComposeFlightRecordTests(unittest.TestCase):
    def setUp(self):
        # icao24, callsign, origin_country, time_position, last_contact,
        # longitude, latitude, baro_altitude, on_ground, velocity, true_track, vertical_rate
        self.state_vector = [
            "abc123",
            "DAL123 ",
            "United States",
            0,
            0,
            -97.0000,
            32.6000,
            1000.0,
            False,
            200.0,
            0.0,
            5.0,
        ]

    @patch("scripts.utils.fetch_route_details")
    @patch("scripts.utils.fetch_fr24_flight_details")
    @patch("scripts.utils.get_recent_flight_details")
    @patch("scripts.utils.get_aircraft_metadata")
    def test_compose_fills_available_fields(self, mock_meta, mock_recent, mock_fr24, mock_route):
        mock_meta.return_value = {
            "operator": "Delta Air Lines",
            "registration": "N123DA",
            "typecode": "B738",
            "model": "Boeing 737-800",
        }
        mock_recent.return_value = {
            "origin": "KATL",
            "destination": "KDFW",
            "actual_departure": "2024-02-14 18:45Z",
            "actual_arrival": "2024-02-14 20:58Z",
            "callsign": "DAL123",
        }
        mock_fr24.return_value = {
            "origin": "Atlanta (ATL)",
            "destination": "Dallas/Fort Worth (DFW)",
            "aircraft_info": "B738 (Boeing 737-8AS)",
            "scheduled_departure": "18:30",
            "actual_departure": "18:45",
            "scheduled_arrival": "21:05",
        }
        mock_route.return_value = {
            "origin": "KATL",
            "destination": "KDFW",
            "operator_iata": "AA",
            "flight_number": "123",
        }

        record = utils.compose_flight_record(self.state_vector)
        self.assertIsNotNone(record)
        row, log_line = record

        self.assertEqual(row[0], "abc123")
        self.assertEqual(row[1], "DAL123")
        self.assertEqual(row[2], "Delta Air Lines")
        self.assertEqual(row[3], "Atlanta (ATL)")  # prefers FR24 contextual names
        self.assertEqual(row[4], "Dallas/Fort Worth (DFW)")
        self.assertEqual(row[6], "3,281 ft")  # 1000 m converted
        self.assertEqual(row[7], "388.8 kt")  # 200 m/s converted to knots
        self.assertEqual(row[12], "984 fpm")  # 5 m/s vertical rate
        self.assertEqual(row[15], "18:45")  # actual departure prefers FR24 explicit time
        self.assertEqual(row[16], "21:05")
        self.assertEqual(row[17], "2024-02-14 20:58Z")
        self.assertEqual(row[18], "Boeing 737-800")
        self.assertEqual(row[19], "N123DA")
        self.assertEqual(row[20], "B738")
        self.assertEqual(row[21], "AA123")
        self.assertIn("Delta Air Lines", log_line)

    @patch("scripts.utils.compose_flight_record")
    def test_log_overhead_flights_collects_rows(self, mock_compose):
        mock_compose.return_value = (["example"], "log line")
        buffer = io.StringIO()
        writer = csv.writer(buffer)

        rows = utils.log_overhead_flights([self.state_vector], writer)

        self.assertEqual(rows, [["example"]])
        self.assertIn("example", buffer.getvalue())

    def test_compose_returns_none_when_location_missing(self):
        invalid_vector = ["abc123", "DAL123", "United States", 0, 0, None, None]
        self.assertIsNone(utils.compose_flight_record(invalid_vector))


if __name__ == "__main__":
    unittest.main()
